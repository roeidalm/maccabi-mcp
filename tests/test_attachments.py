"""Synthetic dashboard, owner cards, and popup traffic confined to an intercepted context."""

from time import monotonic
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import Error, async_playwright

from maccabi_mcp import archive, attachments, documents, online, portal, records, reports

_BUTTON = (
    """<button role="link" onclick="window.open('/example?private','_blank')">לצפייה</button>"""
)
_PDF = b"%PDF-1.7\nxref\n0 1\n0000000000 65535 f \ntrailer\n<<>>\nstartxref\n9\n%%EOF\n"


def _card(label="Card", button=_BUTTON):
    return f"""<div class="demo-module__listitem">
        <div class="demo__SideStripe color-0"></div>
        <span>Example</span><span class="label">{label}</span>{button}</div>"""


def _view(rows, tab="הפניות"):
    return f"""
    <header><a class="Logout__iconText">Exit</a></header>
    <button class="Navigation__buttonExpand">תיק רפואי</button>
    <a class="Navigation__navLink" onclick="labs.hidden=true;cards.hidden=false">
        הפניות אישורים ודפי מידע</a>
    <a class="Navigation__navLink" onclick="labs.hidden=false;cards.hidden=true">תוצאות בדיקות</a>
    <section id="labs" class="TestsResults__wrap___demo">
       <h1>תוצאות בדיקות</h1>
       <ul class="TestsResults__tabsWrap"><li class="active"><a>תוצאות מעבדה אחרונות</a></li></ul>
       <div class="AddNameAndId__wrapFromLobby">
         <span class="AddNameAndId__memberName">Example</span>
         <span class="AddNameAndId__memberID">{"0" * 9}</span>
       </div>
    </section>
    <span class="TimeGreetingText-module__name">Example</span>
    <section id="cards" class="App__inner___demo" hidden>
       <h1>הפניות ומסמכים נוספים</h1>
       <ul class="demo__tabsWrap"><li class="active"><a>{tab}</a></li></ul>
       <div id="rows">{rows}</div>
    </section>
    """


@pytest.fixture
async def service(monkeypatch):
    monkeypatch.setattr(portal, "settle", AsyncMock())
    monkeypatch.setattr(archive, "configured", lambda: True)
    monkeypatch.setattr(archive, "load", lambda: None)
    monkeypatch.setattr(
        documents, "index_pdf", Mock(return_value={"status": "ok", "created": True})
    )
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(chromium_sandbox=True)
        except Error as exc:
            if "Executable doesn't exist" not in str(exc):
                raise
            browser = await pw.chromium.launch(channel="chrome", chromium_sandbox=True)
        context = await browser.new_context(accept_downloads=False, service_workers="block")
        events = []

        async def route(handler):
            if handler.request.url == portal.HOME:
                return await handler.fulfill(body="", content_type="text/html")
            if handler.request.url != portal.HOME + "example?private":
                events.append("unknown")
                return await handler.abort()
            kind = handler.request.resource_type
            events.append(kind)
            if kind == "document":
                return await handler.fulfill(body="Synthetic viewer", content_type="text/html")
            return await handler.fulfill(body=_PDF, content_type="application/pdf")

        await context.route("**/*", route)
        session = portal.Portal()
        session.page = await context.new_page()
        await session.page.goto(portal.HOME)
        await session.page.set_content(_view(_card()))
        session.deadline = monotonic() + 180
        session.dashboard = session.active = True
        session.profile = "Example"
        session.account = records.account_binding("0" * 9)
        yield session, events
        await browser.close()


async def test_referrals_and_certificates_use_only_selected_popup_and_restore(service, capsys):
    session, events = service
    for section, tab in (("referrals", "הפניות"), ("certificates", "אישורים")):
        await session.page.set_content(_view(_card("Other", "") + _card("Selected"), tab))
        assert await attachments.save_attachment(session, section, 1) == {
            "status": "ok",
            "created": True,
            "total": 2,
        }
        documents.index_pdf.assert_called_once_with(session.account, session.profile, _PDF, section)
        documents.index_pdf.reset_mock()
        assert session.page.context.pages == [session.page]
        assert await session.verify()
    assert events == ["document", "fetch"] * 2
    assert capsys.readouterr() == ("", "")


async def test_input_and_approval_checks_before_navigation(service, monkeypatch):
    session, events = service
    monkeypatch.setattr(online, "_cards", AsyncMock())
    for value in (-1, 100, 1.2, False, "0"):
        assert (await attachments.save_attachment(session, "referrals", value))[
            "status"
        ] == "invalid_index"
    for section in ("appointments", "labs", "visits", None):
        assert (await attachments.save_attachment(session, section, 0))[
            "status"
        ] == "unsupported_section"
    for field, value in (
        ("active", False),
        ("deadline", 0),
        ("dashboard", False),
        ("profile", "Other"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(session, field, value)
            assert (await attachments.save_attachment(session, "referrals", 0))["status"] != "ok"
    monkeypatch.setattr(archive, "configured", lambda: False)
    assert await attachments.save_attachment(session, "referrals", 0) == {
        "status": "archive_disabled"
    }
    online._cards.assert_not_awaited()
    documents.index_pdf.assert_not_called()
    assert not events


async def test_ambiguous_hidden_or_other_action_is_never_clicked(service):
    session, events = service
    for button in (
        "",
        _BUTTON * 2,
        _BUTTON.replace("לצפייה", "לצפייה נוספת"),
        _BUTTON.replace('role="link"', ""),
        _BUTTON.replace("<button", "<button disabled"),
        f"<form>{_BUTTON}</form>",
        f'<div style="opacity:0">{_BUTTON}</div>',
        f'<div aria-hidden="true">{_BUTTON}</div>',
    ):
        await session.page.set_content(_view(_card(button=button)))
        assert await attachments.save_attachment(session, "referrals", 0) == {
            "status": "no_attachment",
            "total": 1,
        }
        assert await session.verify()
    documents.index_pdf.assert_not_called()
    assert not events


async def test_lazy_load_and_more_rows_appended_during_click(service):
    session, events = service
    change = _BUTTON.replace(
        "window.open", "rows.append(rows.lastElementChild.cloneNode(true));window.open"
    )
    await session.page.evaluate(
        """card => {
        Element.prototype.scrollIntoView = () => rows.insertAdjacentHTML("beforeend",card)
    }""",
        _card("Later", change),
    )
    assert await attachments.save_attachment(session, "referrals", 1) == {
        "status": "ok",
        "created": True,
        "total": 3,
    }
    assert events == ["document", "fetch"]
    assert await session.verify()


async def test_stop_at_last_card_without_opening_anything(service):
    session, events = service
    assert await attachments.save_attachment(session, "referrals", 2) == {
        "status": "invalid_index",
        "total": 1,
    }
    assert await session.verify()
    assert not events


async def test_verify_original_prefix_and_all_new_cards(service):
    session, events = service
    for change in (
        "rows.firstElementChild.querySelector('.label').innerText='Changed'",
        "rows.firstElementChild.querySelector('span').innerText='Other'",
        "rows.append(rows.firstElementChild.cloneNode(true)); rows.lastElementChild.querySelector('span').innerText='Other'",
    ):
        button = _BUTTON.replace("window.open", change + ";window.open")
        await session.page.set_content(_view(_card("First") + _card("Second", button)))
        result = await attachments.save_attachment(session, "referrals", 1)
        assert result["status"] == "profile_unverified"
        assert session.page.context.pages == [session.page]
        assert await session.verify()
    assert "fetch" not in events
    documents.index_pdf.assert_not_called()


async def test_restore_failure_after_good_fetch_prevents_archiving(service, monkeypatch):
    session, events = service
    monkeypatch.setattr(online, "open_latest", AsyncMock(return_value="Different"))
    assert await attachments.save_attachment(session, "referrals", 0) == {
        "status": "profile_unverified"
    }
    assert session.page.context.pages == [session.page]
    assert events == ["document", "fetch"]
    documents.index_pdf.assert_not_called()


async def test_wrong_origin_and_bad_response_never_reach_index(service, monkeypatch, capsys):
    session, events = service
    page = session.page
    await page.set_content(
        _view(_card(button=_BUTTON.replace("/example", "https://external.invalid/example")))
    )
    assert await attachments.save_attachment(session, "referrals", 0) == {"status": "read_failed"}
    assert not events
    assert page.context.pages == [page]
    await page.set_content(_view(_card()))
    evaluate = page.evaluate

    async def corrupted(script, arg=None):
        if script == reports._FETCH_PDF:
            return "!!!"
        return await evaluate(script, arg)

    monkeypatch.setattr(page, "evaluate", corrupted)
    assert await attachments.save_attachment(session, "referrals", 0) == {"status": "read_failed"}
    assert page.context.pages == [page]
    assert await session.verify()
    documents.index_pdf.assert_not_called()
    assert capsys.readouterr() == ("", "")
