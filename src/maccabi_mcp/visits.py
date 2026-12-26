"""Read PDFs associated with one verified dashboard visit. Never activate booking."""

import asyncio
import re
from contextlib import suppress
from datetime import date
from time import monotonic

from playwright.async_api import TimeoutError as BrowserTimeout

from . import archive, attachments, collector, documents, online, records, reports
from . import portal as site

_ROOT = '[class*="App__inner___"]'
_DATE = '[class*="VisitSummary__date"]'
_PDF = 'button[role=link][aria-label*="PDF"]'
_MAX_FILES = 8
_SUMMARY = """({name,root,date,selector})=>{
 const shown=e=>e.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
    !e.closest('[hidden],[inert],[aria-hidden=true],[aria-busy=true]')
 const one=(parent,sel)=>{
   const found=[...parent.querySelectorAll(sel)].filter(shown)
   return found.length===1?found[0]:null
 }
 const panel=one(document,root)
 const greeting=one(document,'[class*="TimeGreetingText-module__name"]')
 if(!panel || greeting?.innerText.trim()!==name)return null
 const heading=one(panel,'h1')?.innerText.trim()
 const day=one(panel,date)?.innerText.trim()
 if(!heading || !day)return null
 const buttons=[...panel.querySelectorAll(selector)].filter(e=>e.checkVisibility())
 const labels=buttons.map(e=>{
   const label=e.ariaLabel+' '+e.innerText
   if(!shown(e) || e.closest('a,form,nav,aside,footer,[download],[aria-disabled=true],:disabled') ||
       e.hasAttribute('formaction') || !e.ariaLabel.includes('מסמך') ||
       !/סיכום|לצפייה|ביקור/.test(label) || label.includes('זימון'))return null
   return label
 })
 return {day,heading,labels}
}"""


def _days(text):
    for d, m, y in re.findall(r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](\d{4}|\d{2})(?!\d)", text):
        with suppress(ValueError):
            yield date(int(y) + (2000 if len(y) == 2 else 0), int(m), int(d)).isoformat()


async def _read(session, page, account, profile, index):
    rows = (await online._cards(page, "visits", profile))["rows"]
    heading, tab, selector = online._CARDS["visits"]
    root = page.locator(_ROOT + ":visible")
    cards = root.locator(selector + ":visible")

    def verify():
        if not (
            session.active
            and session.dashboard
            and session.page is page
            and session.account == account
            and session.profile == profile
            and site.on_host(page, site.PORTAL)
            and monotonic() < session.deadline
        ):
            raise site.PortalError("profile_unverified")

    async def timeline():
        nonlocal rows
        verify()
        data = await page.evaluate(
            online._TIMELINE,
            {
                "name": profile,
                "heading": heading,
                "tab": tab,
                "selector": selector,
            },
        )
        if (
            not data
            or not rows
            or not (data["total"] == data["matched"] == len(data["rows"]) == await cards.count())
        ):
            raise site.PortalError("profile_unverified")
        current = [collector._redact(row) for row in data["rows"]]
        if current[: len(rows)] != rows:
            raise site.PortalError("profile_unverified")
        rows = current
        verify()

    await timeline()
    while index >= len(rows):
        count = len(rows)
        await cards.nth(count - 1).evaluate("el=>el.scrollIntoView({block:'end'})")
        with suppress(BrowserTimeout):
            await cards.nth(count).wait_for(timeout=2500)
        await site.settle(page)
        await timeline()
        if len(rows) == count:
            return {"status": "invalid_index", "total": count}, [], None

    link = cards.nth(index).locator('div[role=link][tabindex="0"]:visible')
    if await link.count() != 1:
        return {"status": "no_attachment", "total": len(rows)}, [], None
    await link.focus(timeout=4000)
    await timeline()
    if not await link.evaluate("""el=>document.activeElement===el &&
        el.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
        !el.closest('a,button,form,nav,aside,footer,[hidden],[inert],[aria-hidden=true],'+
          '[aria-busy=true],[aria-disabled=true]')"""):
        return {"status": "no_attachment", "total": len(rows)}, [], None
    # The booking button is nested inside this div. Never use pointer coordinates.
    await link.press("Enter", timeout=4000)
    await root.locator(_DATE + ":visible").wait_for(timeout=12000)
    await site.settle(page)
    buttons = root.locator(_PDF + ":visible")

    async def summary():
        verify()
        state = await page.evaluate(
            _SUMMARY,
            {
                "name": profile,
                "root": _ROOT,
                "date": _DATE,
                "selector": _PDF,
            },
        )
        if not state or len(state["labels"]) != await buttons.count():
            raise site.PortalError("profile_unverified")
        verify()
        return state

    initial = await summary()
    days = set(_days(initial["day"]))
    if len(days) != 1 or not days.issubset(_days(rows[index])):
        raise site.PortalError("profile_unverified")

    async def unchanged():
        if await summary() != initial:
            raise site.PortalError("profile_unverified")

    selected = [i for i, label in enumerate(initial["labels"]) if label]
    if len(selected) > _MAX_FILES:
        raise ValueError
    files = []
    for i in selected:
        await unchanged()
        blob = await attachments._fetch(page, buttons.nth(i), unchanged)
        documents._check_pdf(blob)
        if sum(map(len, files)) + len(blob) > 2 * documents.MAX_PDF_BYTES:
            raise ValueError
        files.append(blob)
    await unchanged()
    return {"status": "no_attachment", "total": len(rows)}, files, days.pop()


async def save_attachment(session, index) -> dict:
    """Read every supported PDF on a visit and recheck the ID before committing."""
    if type(index) is not int or not 0 <= index < 100:
        return {"status": "invalid_index"}
    if not archive.configured():
        return {"status": "archive_disabled"}
    if not session.dashboard:
        return {"status": "unsupported_layout"}
    try:
        page, profile = session.page, session.profile
        account = dict(session.account or {})
        if not await reports._verified(session, page, account, profile):
            return {"status": "profile_unverified"}
        try:
            async with asyncio.timeout(80):
                result, files, day = await _read(session, page, account, profile, index)
        finally:
            try:
                async with asyncio.timeout(40):
                    if (
                        not site.on_host(page, site.PORTAL)
                        or await online.open_latest(page, account) != profile
                        or not await reports._verified(session, page, account, profile)
                    ):
                        raise site.PortalError("profile_unverified")
            except Exception:  # noqa: BLE001 - restoration must fail closed.
                raise site.PortalError("profile_unverified") from None
        if not files:
            return result
        created = False
        for blob in files:
            if monotonic() >= session.deadline:
                return {"status": "profile_unverified"}
            saved = documents.index_pdf(account, profile, blob, "visits", day)
            if saved["status"] != "ok":
                return {"status": "read_failed"}
            created |= saved["created"]
        return {"status": "ok", "total": result["total"], "files": len(files), "created": created}
    except records.OwnerMismatch:
        return {"status": "archive_owner_mismatch"}
    except archive.ArchiveError:
        return {"status": "archive_unavailable"}
    except site.PortalError as error:
        if str(error) in {"profile_unverified", "ambiguous_section"}:
            return {"status": "profile_unverified"}
        return {"status": "read_failed"}
    except Exception:  # noqa: BLE001 - never return raw portal details.
        return {"status": "read_failed"}
