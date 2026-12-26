"""Synthetic, network-intercepted visit details with a nested appointment control."""

from unittest.mock import AsyncMock

from test_attachments import _PDF, _view
from test_attachments import service as service  # noqa: PLC0414 - reuse isolated pytest fixture

from maccabi_mcp import attachments, documents, online, visits

_FILE = """<button role="link" aria-label="מסמך PDF סיכום"
    onclick="window.open('/example?private','_blank')">לצפייה</button>"""


def view(buttons=_FILE, day="02/01/2025", focus=""):
    row = f"""<article class="module__listitem"><div class="__SideStripe color-0"></div>
        <span>Example</span><div role="link" tabindex="0" onfocus="{focus}"
          onclick="document.title='bad'"
          onkeydown="if(event.target===this && event.key==='Enter') {{
            rows.hidden=true; summary.hidden=false
          }}">02/01/25
          <button onclick="document.title='bad'">זימון תור</button></div></article>"""
    html = _view(f'<div class="PastVisitsTimeline__lazyLoadingList">{row * 8}</div>')
    return (
        html.replace("הפניות אישורים ודפי מידע", "סיכומי ביקור")
        .replace("הפניות ומסמכים נוספים", "סיכומי ביקור")
        .rsplit("</section>", 1)[0]
        + f'<div id="summary" hidden><span class="VisitSummary__date">{day}</span>{buttons}</div></section>'
    )


async def test_all_verified_visit_pdfs_never_activate_booking(service):
    session, events = service
    excluded = _FILE.replace("מסמך PDF סיכום", "מסמך PDF זימון סיכום")
    await session.page.set_content(view(_FILE + excluded + _FILE))
    documents.index_pdf.side_effect = [
        {"status": "ok", "created": False},
        {"status": "ok", "created": True},
    ]
    result = await visits.save_attachment(session, 7)
    assert result == {"status": "ok", "total": 8, "files": 2, "created": True}
    assert events == ["document", "fetch"] * 2
    assert await session.verify() and not await session.page.title()
    assert session.page.context.pages == [session.page]
    assert documents.index_pdf.call_count == 2
    documents.index_pdf.assert_called_with(
        session.account, session.profile, _PDF, "visits", "2025-01-02"
    )


async def test_invalid_focus_date_and_unsupported_controls(service):
    session, events = service
    for invalid in (-1, False, 100, 1.2):
        assert await visits.save_attachment(session, invalid) == {"status": "invalid_index"}
    for html, status in [
        (view(focus="this.querySelector('button').focus()"), "no_attachment"),
        (view(day="03/01/2025"), "profile_unverified"),
        (view(_FILE.replace("מסמך", "אחר")), "no_attachment"),
        (view(_FILE * 9), "read_failed"),
    ]:
        await session.page.set_content(html)
        assert (await visits.save_attachment(session, 0))["status"] == status
        assert await session.verify() and not await session.page.title()
    assert not events
    documents.index_pdf.assert_not_called()


async def test_changed_summary_and_failed_restore_discard_files(service, monkeypatch):
    session, _ = service

    async def change(page, button, check):
        await page.locator("#cards h1").evaluate("el=>el.innerText='Changed'")
        await check()
        return _PDF

    await session.page.set_content(view())
    monkeypatch.setattr(attachments, "_fetch", change)
    assert await visits.save_attachment(session, 1) == {"status": "profile_unverified"}
    await session.page.set_content(view())
    monkeypatch.setattr(attachments, "_fetch", AsyncMock(return_value=_PDF))
    monkeypatch.setattr(online, "open_latest", AsyncMock(return_value="Other"))
    assert await visits.save_attachment(session, 1) == {"status": "profile_unverified"}
    documents.index_pdf.assert_not_called()
