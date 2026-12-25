"""Synthetic documents only. Intercept every browser request, including pagination."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import async_playwright

from maccabi_mcp import collector, labs, portal

_HEADER = '<header><button aria-label="הצג פרטים של">Example</button></header>'
_NEXT = '<nav><a href="?page=2">הבא</a></nav>'


def _section(content, title="חיסונים"):
    return f"{_HEADER}<main><h1>{title}</h1>{content}</main>"


@pytest.fixture
async def owner():
    async with async_playwright() as pw:
        options = {}
        if not Path(pw.chromium.executable_path).exists():
            chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
            if not chrome.exists():
                pytest.skip("Install Chromium to run offline tests")
            options["executable_path"] = str(chrome)
        browser = await pw.chromium.launch(chromium_sandbox=True, **options)
        page = await browser.new_page(service_workers="block")
        await page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=""))
        await page.goto(portal.HOME)
        p = portal.Portal()
        p.page = page
        p.profile = "Example"
        p.active = True
        p.deadline = portal.monotonic() + 180
        p.screen = AsyncMock(return_value=page)
        yield p
        await browser.close()


async def test_read_only_sections_require_authorization():
    assert collector.SECTIONS[0] == "labs"
    assert set(collector.SECTIONS) == portal.SECTIONS.keys() - {"message", "schedule"}
    p = portal.Portal()
    p.screen = AsyncMock()
    for name in ("message", "schedule", "other"):
        with pytest.raises(portal.PortalError, match="unsupported_section"):
            await collector.collect(p, name)
    with pytest.raises(portal.PortalError, match="profile_unverified"):
        await collector.collect(p, "referrals")
    p.pending = object()
    with pytest.raises(portal.PortalError, match="review_in_progress"):
        await collector.collect(p, "referrals")
    p.screen.assert_not_awaited()


async def test_verified_rows_and_numeric_pagination(owner):
    page = owner.page
    await page.set_content(
        _section(
            "<article>First 000000000 <input value='excluded'></article>"
            "<article hidden>excluded</article>" + _NEXT
        )
    )
    await page.route(
        "**/*",
        lambda route: route.fulfill(
            content_type="text/html; charset=utf-8",
            body=_section("<article>Second</article><nav><button disabled>הבא</button></nav>"),
        ),
    )
    result = await collector.collect(owner, "vaccines")
    assert result == {
        "rows": ["First [redacted]", "Second"],
        "pages": 2,
        "truncated": False,
    }
    assert page.url == portal.HOME + "?page=2"


async def test_reject_ambiguous_unsafe_and_repeated_pages(owner, monkeypatch):
    page = owner.page
    for controls in (
        _NEXT * 2,
        _NEXT.replace("?page=2", "?page=2&action=cancel"),
        _NEXT.replace("?page=2", "https://example.invalid/?page=2"),
        _NEXT.replace("?page=2", "/other?page=2"),
        _NEXT.replace("?page=2", "?page=5"),
        "<nav><button onclick='document.title=1'>הבא</button></nav>",
    ):
        await page.set_content(_section("<article>First</article>" + controls))
        result = await collector.collect(owner, "vaccines")
        assert result == {"rows": ["First"], "pages": 1, "truncated": True}
        assert page.url == portal.HOME and not await page.title()
    body = _section("<article>First</article>" + _NEXT)
    await page.set_content(body)
    await page.route(
        "**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=body)
    )
    monkeypatch.setattr(collector, "_MAX_PAGES", 1)
    assert (await collector.collect(owner, "vaccines"))["truncated"]
    assert page.url == portal.HOME
    monkeypatch.setattr(collector, "_MAX_PAGES", 2)
    assert (await collector.collect(owner, "vaccines")) == {
        "rows": ["First"],
        "pages": 1,
        "truncated": True,
    }
    assert page.url == portal.HOME + "?page=2"


async def test_labs_store_only_readable_result_fields(owner):
    table = """
        <table>
          <tr><th>שם הבדיקה</th><th>תאריך</th><th>תוצאה</th><th>יחידות</th>
              <th>טווח תקין</th><th>excluded</th></tr>
          <tr><td><a href='#excluded'>B12</a></td><td>12/01/2024</td><td>&lt;20</td>
              <td>unit</td><td>1-3</td><td>excluded</td></tr>
          <tr><td>excluded</td><td>invalid</td><td>excluded</td>
              <td>excluded</td><td>excluded</td><td>excluded</td></tr>
        </table>"""
    await owner.page.set_content(_section(table, "תוצאות בדיקות"))
    result = await collector.collect(owner, "labs")
    assert result["truncated"] and result["pages"] == 1
    assert result["skipped_rows"] == 1
    assert len(result["rows"]) == 1 and "excluded" not in str(result)
    match = labs.search_labs("B12", pages=result["rows"], include_values=True)["latest"]
    assert match["value"] == "<20" and match["unit"] == "unit"
    assert match["reference_range"] == "1-3" and match["date"] == "2024-01-12"


async def test_appointments_keep_only_verified_section_data(owner):
    await owner.page.set_content(
        _section(
            """<article>
            <h3>ד"ר בדיקה לדוגמה</h3><span>09/02/27</span> שעה 16:50
            <button onclick="document.title=1">ביטול תור</button>
            </article>""",
            "תורים עתידיים",
        )
        + """<aside><article><h3>ד"ר excluded</h3><span>10/02/27</span> שעה 16:50</article></aside>"""
    )
    result = await collector.collect(owner, "appointments")
    assert not await owner.page.title()
    assert "excluded" not in str(result) and "ביטול" not in str(result)
    assert len(result["appointments"]) == 1
    item = result["appointments"][0]
    assert item["date"] == "2027-02-09" and item["time"] == "16:50"


async def test_only_explicit_verified_empty_notice_can_clear_appointments(owner):
    page = owner.page
    await page.set_content(_section("<p>אין לך תורים עתידיים</p>", "תורים עתידיים"))
    assert await collector.collect(owner, "appointments") == {
        "rows": [],
        "appointments": [],
        "pages": 1,
        "truncated": False,
    }
    for content in (
        "",
        "<p hidden>אין תורים עתידיים</p>",
        "<div aria-busy='true'>לא נמצאו תורים עתידיים</div>",
        "<p>אין תורים עתידיים</p><p>Loading</p>",
    ):
        await page.set_content(_section(content, "תורים עתידיים"))
        with pytest.raises(portal.PortalError, match="no_readable_rows"):
            await collector.collect(owner, "appointments")
    await page.set_content(_section("<article>Example 09/02/27</article>", "תורים עתידיים"))
    result = await collector.collect(owner, "appointments")
    assert result["truncated"] and "appointments" not in result
    assert result["rows"] == ["Example 09/02/27"]


async def test_empty_malformed_and_oversized_screens_are_not_snapshots(owner, monkeypatch):
    for name, html in (
        ("labs", _section("<table><tr><td>test</td></tr></table>", "תוצאות בדיקות")),
        ("vaccines", _section("<article hidden>unavailable</article>")),
    ):
        await owner.page.set_content(html)
        with pytest.raises(portal.PortalError, match="no_readable_rows"):
            await collector.collect(owner, name)
    await owner.page.set_content(_section("<article>Too long</article>"))
    monkeypatch.setattr(collector, "_MAX_BYTES", 2)
    with pytest.raises(portal.PortalError, match="section_too_large"):
        await collector.collect(owner, "vaccines")


async def test_profile_change_during_pagination_invalidates_whole_section(owner):
    await owner.page.set_content(_section("<article>First</article>" + _NEXT))
    await owner.page.route(
        "**/*",
        lambda route: route.fulfill(
            content_type="text/html; charset=utf-8",
            body=_section("<article>Second</article>").replace("Example", "Second"),
        ),
    )
    with pytest.raises(portal.PortalError, match="profile_unverified"):
        await collector.collect(owner, "vaccines")
