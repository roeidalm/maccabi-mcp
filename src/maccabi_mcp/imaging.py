"""Read visible owner X-ray summaries from the Online results timeline."""

from __future__ import annotations

import asyncio
import re
from contextlib import suppress
from time import monotonic

from playwright.async_api import Error
from playwright.async_api import TimeoutError as BrowserTimeout

from . import archive, attachments, collector, documents, online, records, reports
from . import portal as site

_RESULTS = "תוצאות בדיקות"
_XRAY = "רנטגן"
_FILTERS = '[class*="TimeLineFilters__filtersContainer"]'
_ROWS = '[class*="module__listitem"]'

# Read the selected filter labels and the owner-checked cards in a single DOM snapshot.
# An option visible in a still-open menu is not evidence of a selected filter.
_READ = (
    r"""args => {
      const shown = el => el.checkVisibility({visibilityProperty:true, opacityProperty:true}) &&
        !el.closest('[hidden],[inert],[aria-hidden=true],[aria-busy=true]');
      const all = (root, selector) => [...root.querySelectorAll(selector)].filter(shown);
      const roots = all(document, '[class*="App__inner___"]');
      if (roots.length !== 1) return null;
      const [root] = roots;
      const panels = all(root, args.filters);
      if (panels.length !== 1) return null;
      const [filters] = panels;
      if (all(filters, '[aria-expanded=true],[role=listbox],[role=menu]').length) return null;
      const labels = all(filters, 'button').map(el => el.innerText.trim());
      if (labels.includes('כל הבדיקות') ||
          labels.filter(t => t === 'רנטגן').length !== 1 ||
          labels.filter(t => t === 'כל השנים').length !== 1) return null;
      if (all(root, args.selector).some(el => el.closest(
          'a,button,[role=button],nav,aside,footer,form'))) return null;
      return ("""
    + online._TIMELINE
    + """)(args);
    }"""
)


async def _read(page, profile):
    tab = page.locator(online._LABS_TAB).filter(has_text=online._exact(_RESULTS))
    await online._click(page, tab)
    panel = page.locator(_FILTERS + ":visible")
    await panel.wait_for(timeout=15000)
    for label in ("כל הבדיקות", _XRAY):
        button = panel.locator("button:visible").filter(has_text=online._exact(label))
        await button.wait_for(timeout=7000)
        if not await button.evaluate("""el =>
            el.checkVisibility({visibilityProperty:true, opacityProperty:true}) &&
            !el.closest('[hidden],[aria-busy=true]')"""):
            raise site.PortalError("section_unverified")
        await online._click(page, button)
    await site.settle(page)
    if not site.on_host(page, site.PORTAL):
        raise site.PortalError("profile_unverified")
    await page.locator(_ROWS + ":visible").first.wait_for(timeout=7000)
    return await _snapshot(page, profile)


async def _snapshot(page, profile):
    if not site.on_host(page, site.PORTAL):
        raise site.PortalError("profile_unverified")
    data = await page.evaluate(
        _READ,
        {
            "name": profile,
            "heading": _RESULTS,
            "tab": _RESULTS,
            "selector": _ROWS,
            "filters": _FILTERS,
        },
    )
    if not site.on_host(page, site.PORTAL):
        raise site.PortalError("profile_unverified")
    if not data or not data["total"]:
        raise site.PortalError("no_readable_rows")
    if data["matched"] != data["total"] or len(data["rows"]) != data["total"]:
        raise site.PortalError("ambiguous_section")
    rows = [collector._redact(row) for row in data["rows"]]
    if not all(re.search(r"(?<!\w)רנטגן(?!\w)", row) for row in rows):
        raise site.PortalError("ambiguous_section")
    return {"rows": rows, "pages": 1, "truncated": True}


async def _attachment(session, page, profile, account, index):
    rows = (await _read(page, profile))["rows"]
    cards = page.locator('[class*="App__inner___"]:visible').locator(_ROWS + ":visible")

    async def check_rows():
        nonlocal rows
        current = (await _snapshot(page, profile))["rows"]
        if (
            current[: len(rows)] != rows
            or await cards.count() != len(current)
            or not session.active
            or not session.dashboard
            or session.page is not page
            or session.profile != profile
            or session.account != account
            or monotonic() >= session.deadline
        ):
            raise site.PortalError("profile_unverified")
        rows = current

    await check_rows()
    while index >= len(rows):
        count = len(rows)
        await cards.nth(count - 1).evaluate("el => el.scrollIntoView({block:'end'})")
        with suppress(BrowserTimeout):
            await cards.nth(count).wait_for(timeout=2500)
        await site.settle(page)
        await check_rows()
        if count == len(rows):
            return {"status": "invalid_index", "total": count}, None
    button = (
        cards.nth(index)
        .locator('[class*="TimeLine__listPiped"] button[role=link][aria-label*="PDF"]:visible')
        .filter(has_text=online._exact("לצפייה"))
    )
    if await button.count() != 1 or not await button.evaluate("""el =>
        el.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
        el.innerText.trim()==='לצפייה' && !el.closest(
          'a,nav,aside,footer,form,[href],[formaction],[hidden],[inert],[aria-hidden=true],'+
          '[aria-busy=true],[aria-disabled=true],:disabled,[download]')"""):
        return {"status": "no_attachment", "total": len(rows)}, None
    await check_rows()
    payload = await attachments._fetch(page, button, check_rows)
    await check_rows()
    return {"total": len(rows)}, payload


async def save_attachment(session, index: int) -> dict:
    """Archive one owner-selected X-ray PDF after returning to the verified lab tab."""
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
            async with asyncio.timeout(85):
                result, payload = await _attachment(session, page, profile, account, index)
        finally:
            try:
                async with asyncio.timeout(40):
                    if (
                        not site.on_host(page, site.PORTAL)
                        or await online.open_latest(page, account) != profile
                        or not await reports._verified(session, page, account, profile)
                    ):
                        raise site.PortalError("profile_unverified")
            except Exception:  # noqa: BLE001 - no write on any restoration failure.
                raise site.PortalError("profile_unverified") from None
        if payload is not None:
            result.update(documents.index_pdf(account, profile, payload, "imaging"))
        return result
    except records.OwnerMismatch:
        return {"status": "archive_owner_mismatch"}
    except archive.ArchiveError:
        return {"status": "archive_unavailable"}
    except site.PortalError as exc:
        if str(exc) in {"profile_unverified", "ambiguous_section"}:
            return {"status": "profile_unverified"}
        return {"status": "read_failed"}
    except Exception:  # noqa: BLE001 - no URLs, document content or browser diagnostics.
        return {"status": "read_failed"}


async def collect(session) -> dict:
    """Always return to the same ID-verified owner before releasing any rows."""
    page, profile, account = session.page, session.profile, session.account
    if not session.active or not page or not profile or not account:
        raise site.PortalError("profile_unverified")
    try:
        if not await session.verify() or not site.on_host(page, site.PORTAL):
            raise site.PortalError("profile_unverified")
        return await _read(page, profile)
    except Error:
        raise site.PortalError("section_unavailable") from None
    finally:
        try:
            restored = await online.open_latest(page, account)
        except (Error, site.PortalError):
            restored = None
        if (
            restored != profile
            or not session.active
            or session.page is not page
            or session.profile != profile
            or session.account != account
            or not site.on_host(page, site.PORTAL)
        ):
            raise site.PortalError("profile_unverified")
