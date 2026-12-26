"""In-memory owner lab downloads. All browser requests are intercepted."""

import base64
from time import monotonic
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import Error, async_playwright

from maccabi_mcp import archive, documents, online, portal, records, reports

_BUTTON = """
  <button class="SavePrint__savePrintBtn___synthetic"
          aria-label="שמירה - קובץ PDF נפתח בכרטיסייה חדשה"
          onclick="location.href='/synthetic.pdf?excluded'">שמירה</button>"""
_HEADER = b"%PDF-1.7\n%synthetic\n"
_PDF = (
    _HEADER
    + b"xref\n0 1\n0000000000 65535 f \ntrailer\n<< /Size 1 >>\nstartxref\n"
    + str(len(_HEADER)).encode()
    + b"\n%%EOF\n"
)


def _dashboard(button=_BUTTON):
    return f"""
        <section class="TestsResults__wrap___synthetic">
          <h1>תוצאות בדיקות</h1>
          <ul class="TestsResults__tabsWrap"><li class="active"><a>תוצאות מעבדה אחרונות</a></li></ul>
          <div class="AddNameAndId__wrapFromLobby">
            <span class="AddNameAndId__memberName">Synthetic</span>
            <span class="AddNameAndId__memberID">{"0" * 9}</span>
          </div>
          {button}
        </section>"""


@pytest.fixture
async def service(monkeypatch):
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
        seen = []

        async def route(handler):
            if handler.request.url == portal.HOME:
                return await handler.fulfill(body="", content_type="text/html")
            if handler.request.url == portal.HOME + "synthetic.pdf?excluded":
                seen.append(handler.request.resource_type)
                return await handler.fulfill(
                    body=_PDF,
                    content_type="application/pdf",
                    headers={"Content-Disposition": "attachment"},
                )
            await handler.abort()

        await context.route("**/*", route)
        session = portal.Portal()
        session.page = await context.new_page()
        await session.page.goto(portal.HOME)
        await session.page.set_content(_dashboard())
        session.deadline = monotonic() + 180
        session.dashboard = session.active = True
        session.profile = "Synthetic"
        session.account = records.account_binding("0" * 9)
        yield session, seen
        await browser.close()


async def test_download_event_and_in_memory_fetch_without_accepting_files(service, capsys):
    session, seen = service
    result = await reports.save_lab_report(session)
    assert result == {"status": "ok", "created": True}
    assert seen == ["document", "fetch"]
    documents.index_pdf.assert_called_once_with(session.account, session.profile, _PDF, "labs")
    assert capsys.readouterr() == ("", "")


async def test_save_requires_unique_visible_unambiguous_control(service):
    session, seen = service
    for button in [
        _BUTTON * 2,
        _BUTTON.replace(">שמירה<", ">שמירה נוספת<"),
        _BUTTON.replace("בכרטיסייה חדשה", "אחר"),
        _BUTTON.replace("SavePrint__savePrintBtn", "other"),
        f'<div style="opacity:0">{_BUTTON}</div>',
        f'<div aria-hidden="true">{_BUTTON}</div>',
        f"<form>{_BUTTON}</form>",
        _BUTTON.replace("<button", "<button disabled"),
    ]:
        await session.page.set_content(_dashboard(button))
        assert (await reports.save_lab_report(session))["status"] != "ok"
    assert seen == []
    documents.index_pdf.assert_not_called()


async def test_only_owner_active_latest_dashboard_before_and_after_fetch(service, monkeypatch):
    session, seen = service
    page = session.page
    for markup in [
        _dashboard().replace("תוצאות מעבדה אחרונות", "Other"),
        _dashboard().replace("0" * 9, "1" * 9),
        _dashboard().replace("Synthetic", "Other"),
    ]:
        await page.set_content(markup)
        assert await reports.save_lab_report(session) == {"status": "profile_unverified"}
    await page.set_content(_dashboard())
    for attr, changed in [("deadline", 0), ("active", False), ("dashboard", False)]:
        with monkeypatch.context() as patch:
            patch.setattr(session, attr, changed)
            assert (await reports.save_lab_report(session))["status"] != "ok"
    assert seen == []

    # Change the member badge while receiving a valid same-origin response.
    await page.evaluate("""() => {
      const fetchReal = window.fetch;
      window.fetch = async (...args) => {
        const response = await fetchReal(...args);
        document.querySelector('.AddNameAndId__memberID').innerText = '0';
        return response;
      }
    }""")
    assert await reports.save_lab_report(session) == {"status": "profile_unverified"}
    assert seen == ["document", "fetch"]
    documents.index_pdf.assert_not_called()


async def test_reject_download_outside_portal_before_fetch(service):
    session, seen = service
    button = _BUTTON.replace(
        "location.href='/synthetic.pdf?excluded'",
        "const a=document.createElement('a'); a.href='data:application/pdf,synthetic';"
        "a.download='synthetic.pdf'; a.click()",
    )
    await session.page.set_content(_dashboard(button))
    await session.page.evaluate("() => { window.fetch = () => { document.title='bad'; } }")
    assert await reports.save_lab_report(session) == {"status": "read_failed"}
    assert not await session.page.title()
    assert seen == []
    documents.index_pdf.assert_not_called()


async def test_stream_limit_mime_type_status_and_redirects(service):
    session, _ = service
    page = session.page
    url = portal.HOME + "synthetic.pdf?excluded"
    await page.evaluate("""() => {
      window.fetch = async (url, options) => {
        if (options.mode!=='same-origin' || options.cache!=='no-store' ||
            options.redirect!=='error' || !(options.signal instanceof AbortSignal))
          throw Error('missing fetch safeguards');
        const {chunks, type, size, status, redirected} = window.fixture;
        const body = new ReadableStream({start(controller) {
          for (const n of chunks) controller.enqueue(new Uint8Array(n));
          controller.close();
        }});
        const response = new Response(body, {status, headers:{'Content-Type': type}});
        if (size !== null) response.headers.set('Content-Length', String(size));
        if (redirected) Object.defineProperty(response,'redirected',{value:true});
        return response;
      };
    }""")
    setup = {
        "chunks": [2, 2],
        "type": "application/pdf; charset=binary",
        "size": None,
        "status": 200,
        "redirected": False,
    }

    async def fetch(**changes):
        await page.evaluate("args => { window.fixture = args; }", {**setup, **changes})
        return await page.evaluate(reports._FETCH_PDF, {"url": url, "limit": 4})

    assert await fetch() == base64.b64encode(bytes(4)).decode("ascii")
    for changes in [
        {"chunks": [2, 2, 1]},
        {"chunks": [5], "size": 3},
        {"chunks": []},
        {"size": 5},
        {"type": "text/html"},
        {"type": "application/pdfx"},
        {"status": 206},
        {"status": 401},
        {"redirected": True},
    ]:
        assert await fetch(**changes) is None


async def test_no_sensitive_failures_or_invalid_base64_reach_archive(service, monkeypatch, capsys):
    session, _ = service
    evaluate = session.page.evaluate

    async def invalid_encoding(script, arg=None):
        if script == reports._FETCH_PDF:
            return "!!!!"
        return await evaluate(script, arg)

    monkeypatch.setattr(session.page, "evaluate", invalid_encoding)
    assert await reports.save_lab_report(session) == {"status": "read_failed"}
    monkeypatch.setattr(
        online, "_click", AsyncMock(side_effect=Error("excluded URL or private data"))
    )
    assert await reports.save_lab_report(session) == {"status": "read_failed"}
    documents.index_pdf.assert_not_called()
    assert capsys.readouterr() == ("", "")


async def test_disabled_archive_and_index_errors_are_private(service, monkeypatch):
    session, seen = service
    with monkeypatch.context() as patch:
        patch.setattr(archive, "configured", lambda: False)
        assert await reports.save_lab_report(session) == {"status": "archive_disabled"}
    assert seen == []
    documents.index_pdf.assert_not_called()

    for exc, status in [
        (archive.ArchiveError("excluded"), "archive_unavailable"),
        (records.OwnerMismatch("excluded"), "archive_owner_mismatch"),
    ]:
        documents.index_pdf.side_effect = exc
        assert await reports.save_lab_report(session) == {"status": status}
