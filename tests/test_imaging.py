"""Offline X-ray timeline tests. No requests reach a real service."""

from time import monotonic
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import Error, async_playwright

from maccabi_mcp import archive, attachments, documents, imaging, online, portal, records

_ROW = """
    <article class="module__listitem___demo">
      <div class="Demo__SideStripe color-0"></div>
      <span>Synthetic</span><span>רנטגן</span><div>Example</div>
      <span aria-hidden="true">Excluded</span><button>Excluded</button>
      <a href="/excluded">Excluded</a>
    </article>
"""


def _dashboard(rows):
    return f"""
      <header><a class="Logout__iconText">Sign out</a>
        <button class="Navigation__buttonExpand">תיק רפואי</button>
      </header>
      <div class="TimeGreetingText-module__name">Synthetic</div>
      <main class="App__inner___demo">
        <section class="TestsResults__wrap___demo">
          <h1>תוצאות בדיקות</h1>
          <ul class="TestsResults__tabsWrap">
            <li id="recent" class="active"><a href="#" onclick="show(true)">תוצאות מעבדה אחרונות</a></li>
            <li id="tests"><a href="#" onclick="show(false)">תוצאות בדיקות</a></li>
          </ul>
          <div id="badge" class="AddNameAndId__wrapFromLobby">
            <span class="AddNameAndId__memberName">Synthetic</span>
            <span class="AddNameAndId__memberID">{"0" * 9}</span>
          </div>
          <div id="timeline" hidden>
            <div class="TimeLineFilters__filtersContainer">
              <button id="category" onclick="openMenu()">כל הבדיקות</button>
              <button>כל השנים</button>
              <button id="xray" hidden onclick="choose()">רנטגן</button>
            </div>
            <div id="cards" hidden>{rows}</div>
          </div>
        </section>
      </main>
      <script>
        function show(latest) {{
          document.querySelector('#recent').classList.toggle('active', latest);
          document.querySelector('#tests').classList.toggle('active', !latest);
          document.querySelector('#badge').hidden = !latest;
          document.querySelector('#timeline').hidden = latest;
        }}
        function openMenu() {{
          document.querySelector('#category').setAttribute('aria-expanded','true');
          document.querySelector('#xray').hidden = false;
        }}
        function choose() {{
          document.querySelector('#category').innerText = 'רנטגן';
          document.querySelector('#category').setAttribute('aria-expanded','false');
          document.querySelector('#xray').hidden = true;
          document.querySelector('#cards').hidden = false;
        }}
      </script>
    """


@pytest.fixture
async def session(monkeypatch):
    monkeypatch.setattr(archive, "configured", lambda: True)
    monkeypatch.setattr(archive, "load", lambda: None)
    monkeypatch.setattr(portal, "settle", AsyncMock())
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(chromium_sandbox=True)
        except Error as exc:
            if "Executable doesn't exist" not in str(exc):
                raise
            browser = await pw.chromium.launch(channel="chrome", chromium_sandbox=True)
        context = await browser.new_context(accept_downloads=False, service_workers="block")
        await context.route("**/*", lambda route: route.fulfill(body="", content_type="text/html"))
        service = portal.Portal()
        service.page = await context.new_page()
        await service.page.goto(portal.HOME)
        service.account = records.account_binding("0" * 9)
        service.dashboard = service.active = True
        service.profile = "Synthetic"
        service.deadline = monotonic() + 180
        yield service
        await browser.close()


async def test_visible_owner_xray_only_with_redaction_and_restoration(session):
    row = _ROW.replace("Example", "Example excluded@example.invalid https://example.invalid x")
    rows = row + f'<div aria-hidden="true">{_ROW}</div>' + f"<div hidden>{_ROW}</div>"
    await session.page.set_content(_dashboard(rows))
    assert await imaging.collect(session) == {
        "rows": ["רנטגן Example [redacted] [redacted] x"],
        "pages": 1,
        "truncated": True,
    }
    assert await session.verify()


async def test_mixed_or_unreadable_rows_discard_the_entire_collection(session):
    for invalid in [
        _ROW.replace("Synthetic", "Other"),
        _ROW.replace("color-0", "color-1"),
        _ROW.replace("רנטגן", "Other"),
        _ROW.replace("רנטגן", "<a>רנטגן</a>"),
        _ROW.replace("רנטגן", "רנטגןנוסף"),
        _ROW.replace("Example", "x" * 1201),
        f"<aside>{_ROW}</aside>",
    ]:
        await session.page.set_content(_dashboard(_ROW + invalid))
        with pytest.raises(portal.PortalError, match="ambiguous_section|no_readable_rows"):
            await imaging.collect(session)
        assert await session.verify()


async def test_filter_checks_are_atomic_with_heading_and_tab(session):
    markup = _dashboard(_ROW)
    for invalid in [
        markup.replace("כל השנים", "Other"),
        markup.replace(".innerText = 'רנטגן'", ".innerText = 'Other'"),
        markup.replace("'aria-expanded','false'", "'aria-expanded','true'"),
        markup.replace(
            "function choose() {",
            """function choose() {
          document.querySelector('h1').innerText='Other';
        """,
        ).replace(
            "function show(latest) {",
            """function show(latest) {
          document.querySelector('h1').innerText='תוצאות בדיקות';
        """,
        ),
        markup.replace("classList.toggle('active', !latest)", "classList.toggle('active', false)"),
        markup.replace("TimeGreetingText-module__name", "other"),
    ]:
        await session.page.set_content(invalid)
        with pytest.raises(portal.PortalError, match="no_readable_rows"):
            await imaging.collect(session)
        assert await session.verify()


async def test_no_ambiguous_or_unsafe_filter_click_and_restore_after_failure(session):
    markup = _dashboard(_ROW)
    for invalid in [
        markup.replace('<button id="category"', '<button>כל הבדיקות</button><button id="category"'),
        markup.replace('<button id="xray"', '<button disabled id="xray"'),
    ]:
        await session.page.set_content(invalid)
        with pytest.raises(portal.PortalError, match="section_unavailable|unsafe_or_ambiguous"):
            await imaging.collect(session)
        assert await session.verify()
        assert not await session.page.locator("#cards").is_visible()


async def test_owner_change_or_unverified_return_never_delivers_rows(session, monkeypatch):
    for restored in [None, "Other", Error("excluded")]:
        await session.page.set_content(_dashboard(_ROW))
        restore = AsyncMock(return_value=restored)
        if isinstance(restored, Error):
            restore.side_effect = restored
        monkeypatch.setattr(online, "open_latest", restore)
        with pytest.raises(portal.PortalError, match="^profile_unverified$"):
            await imaging.collect(session)
        restore.assert_awaited_once_with(session.page, session.account)


_PDF = """
    <div class="TimeLine__listPiped___demo">
        <button role="link" aria-label="לצפייה בקובץ PDF">לצפייה</button>
    </div>
"""


def _card(control):
    return _ROW.replace("<button>Excluded</button>", control)


async def test_save_only_requested_pdf_after_owner_restore(session, monkeypatch):
    await session.page.set_content(_dashboard(_ROW + _card(_PDF)))

    async def fetch(page, button, check_rows):
        assert page is session.page and await button.is_visible()
        await check_rows()
        return b"synthetic"

    index = Mock(return_value={"status": "ok", "created": True})
    monkeypatch.setattr(attachments, "_fetch", fetch)
    monkeypatch.setattr(documents, "index_pdf", index)
    assert await imaging.save_attachment(session, 1) == {
        "status": "ok",
        "created": True,
        "total": 2,
    }
    index.assert_called_once_with(session.account, session.profile, b"synthetic", "imaging")
    assert await session.verify()


async def test_skip_external_ambiguous_and_unsafe_viewers(session, monkeypatch):
    fetch = AsyncMock()
    index = Mock()
    monkeypatch.setattr(attachments, "_fetch", fetch)
    monkeypatch.setattr(documents, "index_pdf", index)
    for bad in [False, 100, -1, "0"]:
        assert await imaging.save_attachment(session, bad) == {"status": "invalid_index"}
    for control in [
        _PDF.replace("PDF", "external"),
        _PDF.replace("TimeLine__listPiped", "other"),
        _PDF.replace("<button", "<button disabled"),
        _PDF.replace("<button", '<button href="https://example.invalid"'),
        _PDF.replace(">לצפייה<", ">לצפייה נוספת<"),
        _PDF * 2,
    ]:
        await session.page.set_content(_dashboard(_card(control)))
        assert await imaging.save_attachment(session, 0) == {"status": "no_attachment", "total": 1}
        assert await session.verify()
    fetch.assert_not_awaited()
    index.assert_not_called()


async def test_no_write_if_rows_change_or_restore_fails(session, monkeypatch):
    index = Mock()
    monkeypatch.setattr(documents, "index_pdf", index)

    async def switched(page, button, check_rows):
        await page.locator(".color-0").evaluate("el => el.classList.remove('color-0')")
        await check_rows()
        return b"excluded"

    monkeypatch.setattr(attachments, "_fetch", switched)
    await session.page.set_content(_dashboard(_card(_PDF)))
    assert await imaging.save_attachment(session, 0) == {"status": "profile_unverified"}
    assert await session.verify()

    await session.page.set_content(_dashboard(_card(_PDF)))
    monkeypatch.setattr(attachments, "_fetch", AsyncMock(return_value=b"excluded"))
    monkeypatch.setattr(online, "open_latest", AsyncMock(return_value="Other"))
    assert await imaging.save_attachment(session, 0) == {"status": "profile_unverified"}
    index.assert_not_called()
