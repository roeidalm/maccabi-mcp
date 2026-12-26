"""Offline synthetic comparison screens. No portal login, account or real measurements."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from playwright.async_api import Error, async_playwright

from maccabi_mcp import archive, cli, history, ipc, latest, online, portal, records


@pytest.fixture
async def page():
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(chromium_sandbox=True)
        except Error as exc:
            if "Executable doesn't exist" not in str(exc):
                raise
            browser = await pw.chromium.launch(channel="chrome", chromium_sandbox=True)
        tab = await browser.new_page(service_workers="block")
        await tab.route("**/*", lambda route: route.fulfill(content_type="text/html", body=""))
        await tab.goto(portal.HOME)
        yield tab
        await browser.close()


def _row(day, html):
    return f"""<article class="ResultRow__rowWrapper">
        <span class="ResultRow__labDate">{day}</span>{html}</article>"""


def _compare(rows):
    return f"""<span class="TimeGreetingText-module__name">Owner</span>
        <h1 class="Comparision__testCompareHeadline">Example</h1>
        <section class="Comparision__resultsWrapper">{rows}</section>"""


async def test_only_visible_comparison_rows_and_unambiguous_values(page):
    scale = """<div class="ResultRow__scalaContent">
        <span class="module__result___x">&lt;4</span><span class="module__unit___x">U</span>
        </div>"""
    pair = '<div class="ResultRow__content___x"><span>unit</span><span>3,4</span></div>'
    text = """<div class="ResultRow__content___x">
        <span class="ResultRowContent__contentLtr">Synthetic</span></div>"""
    rows = (
        _row("01/04/20", scale)
        + _row("02/04/20", pair)
        + _row("03/04/20", text)
        + _row("04/04/20", scale + pair)
    )
    ignored = _row("Excluded", pair)
    rows += f'<div aria-hidden="true">{ignored}</div><aside>{ignored}</aside>'
    await page.set_content(_compare(rows) + ignored)
    result = await page.evaluate(history._HISTORY, {"owner": "Owner", "name": "Example"})
    assert [(r["day"], r["value"], r["unit"]) for r in result] == [
        ("01/04/20", "<4", "U"),
        ("02/04/20", "3,4", "unit"),
        ("03/04/20", "Synthetic", ""),
        ("04/04/20", "", ""),
    ]
    assert all(r["name"] == "Example" for r in result)


async def test_comparison_requires_unique_panel_owner_and_exact_test(page):
    valid = _compare(_row("01/04/20", ""))
    for markup in (
        valid.replace("Owner", "Other"),
        valid.replace("Example", "ExampleExtended"),
        valid + '<section class="Comparision__resultsWrapper">Other</section>',
        f'<div aria-busy="true">{valid}</div>',
    ):
        await page.set_content(markup)
        assert await page.evaluate(history._HISTORY, {"owner": "Owner", "name": "Example"}) is None


def _screen(day, buttons=1):
    compare = """<button class="ResultsRow__compair"
        onclick="this.closest('main').hidden=true;document.querySelector('#compare').hidden=false">
        Compare</button>"""
    return f"""<main class="Results__lasttests">
          <article class="ResultsRow__testItemLine">
            <div class="ResultsRow__tNameNdate">
              <span class="ResultsRow__bold500">Example</span>
              <span class="ResultsRow__labDate">01/04/20</span>
            </div>{compare * buttons}
          </article>
        </main>
        <div id="compare" hidden>
          {_compare(_row(day, ""))}
          <button class="Comparision__topBtn___x"
            onclick="this.closest('#compare').hidden=true;document.querySelector('main').hidden=false">
            Back</button>
        </div>"""


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setattr(online, "verified_member", AsyncMock(return_value="Owner"))
    return SimpleNamespace(
        active=True, profile="Owner", account=object(), verify=AsyncMock(return_value=True)
    )


async def test_one_test_checks_latest_day_and_rechecks_owner_on_return(page, session):
    await page.set_content(_screen("01/04/20", buttons=2))
    assert await history.one_test(page, session, 0) == []
    for day, count in (("01/04/20", 1), ("02/04/20", 0)):
        await page.set_content(_screen(day))
        assert len(await history.one_test(page, session, 0)) == count
        assert await page.locator(history._ROWS).count() == 1
    online.verified_member.side_effect = ["Owner", "Other"]
    with pytest.raises(portal.PortalError, match="profile_unverified"):
        await history.one_test(page, session, 0)


async def test_origin_change_after_read_discards_the_result(page, session, monkeypatch):
    await page.set_content(_screen("01/04/20"))
    evaluate = page.evaluate

    async def redirect(script, arg=None):
        values = await evaluate(script, arg)
        if script == history._HISTORY:
            await page.goto("https://example.invalid/signed-out")
        return values

    monkeypatch.setattr(page, "evaluate", redirect)
    with pytest.raises(portal.PortalError, match="profile_unverified"):
        await history.one_test(page, session, 0)


async def test_owner_step_stores_comparison_and_keeps_baseline_and_history(page, monkeypatch):
    service = portal.Portal()
    service.page = page
    service.active = service.dashboard = True
    service.deadline = portal.monotonic() + 120
    service.profile = "Owner"
    service.account = {"synthetic": True}
    monkeypatch.setattr(online, "verified_member", AsyncMock(return_value="Owner"))
    monkeypatch.setattr(archive, "configured", lambda: True)
    monkeypatch.setattr(archive, "load", Mock(return_value=None))
    monkeypatch.setattr(archive, "save", Mock())
    data = records.check_profile(service.account, service.profile)
    old = latest.normalize_latest([{"name": "Prior", "day": "01/01/19"}])
    records.store(data, "labs", old)
    archive.load.return_value = data
    archive.save.reset_mock()
    screen = _screen("01/04/20").replace(
        _row("01/04/20", ""), _row("01/04/20", "") + _row("01/04/19", "")
    )
    await page.set_content(f"""
        <section class="TestsResults__wrap___synthetic">
        <h1>תוצאות בדיקות</h1>
        <ul class="TestsResults__tabsWrap"><li class="active"><a>תוצאות מעבדה אחרונות</a></li></ul>
        {screen}</section>""")
    for invalid in (-1, 1, False, "0"):
        result = await service.dispatch("history_step", {"index": invalid})
        assert result["status"] == "invalid_index"
    archive.save.assert_not_called()
    for _ in range(2):
        result = await service.dispatch("history_step", {"index": 0})
        assert result == {"status": "limited", "total": 1, "stored_rows": 3, "compared": True}
    assert archive.save.call_count == 2
    assert records.query("labs", {"query": "Example"})["count"] == 2
    assert records.query("labs", {"query": "Prior"})["count"] == 1
    assert data["sections"]["labs"]["limited"]
    assert service.page is page


async def test_step_is_owner_only_and_requires_approved_idle_dashboard(monkeypatch):
    assert "history_step" in ipc.OWNER and "history_step" not in ipc.TOOLS
    assert await ipc.request("history_step", index=0) == {"status": "unsupported"}
    service = portal.Portal()
    params = {"index": 0}
    assert (await service.dispatch("history_step", params))["status"] == "login_required"
    service.active = True
    service.verify = AsyncMock(return_value=True)
    service.deadline = portal.monotonic() + 120
    monkeypatch.setattr(archive, "configured", lambda: False)
    assert (await service.dispatch("history_step", params))["status"] == "archive_disabled"
    monkeypatch.setattr(archive, "configured", lambda: True)
    assert (await service.dispatch("history_step", params))["status"] == "unsupported_layout"
    service.pending = ("review", object(), service.deadline)
    assert (await service.dispatch("history_step", params))["status"] == "review_in_progress"


async def test_cli_one_owner_call_per_comparison_stops_and_resumes(monkeypatch, capsys):
    step = {"status": "limited", "total": 3, "compared": True, "stored_rows": 5}
    send = AsyncMock(side_effect=[step, {"status": "login_required"}, step])
    monkeypatch.setattr(cli, "request", send)
    args = SimpleNamespace(command="sync-history", start=1)
    assert await cli.control(args) == 1
    report = json.loads(capsys.readouterr().out)
    assert report == {"status": "login_required", "resume_from": 2, "processed": 1}
    args.start = report["resume_from"]
    assert await cli.control(args) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "partial" and report["resume_from"] is None
    assert send.await_args_list == [call("history_step", owner=True, index=i) for i in (1, 2, 2)]
