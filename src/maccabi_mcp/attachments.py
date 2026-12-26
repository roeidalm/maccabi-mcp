"""Read the selected owner's referral or certificate through its visible view button."""

from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
from time import monotonic

from playwright.async_api import TimeoutError as BrowserTimeout

from . import archive, collector, documents, online, records, reports
from . import portal as site


async def _fetch(page, button, check_rows):
    """Allow only the portal origin while opening the temporary viewer."""
    popups = []
    blocked = False

    async def guard(route):
        nonlocal blocked
        if not site.on_host(route.request, site.PORTAL):
            if route.request.is_navigation_request():
                blocked = True
            await route.abort()
            return
        await route.fallback()

    context = page.context
    await context.route("**/*", guard)
    opened = popups.append
    page.on("popup", opened)
    try:
        async with page.expect_popup(timeout=15000) as event:
            await online._click(page, button)
        popup = await event.value
        await check_rows()
        if blocked:
            raise ValueError
        await popup.wait_for_url(f"https://{site.PORTAL}/**", wait_until="commit", timeout=15000)
        url = popup.url
        if (
            blocked
            or popups != [popup]
            or not site.on_host(popup, site.PORTAL)
            or not url.startswith(f"https://{site.PORTAL}/")
        ):
            raise ValueError
        await check_rows()
        limit = documents.MAX_PDF_BYTES
        encoded = await page.evaluate(reports._FETCH_PDF, {"url": url, "limit": limit})
        await check_rows()
        if blocked or popups != [popup] or popup.url != url:
            raise ValueError
        if not isinstance(encoded, str) or not 0 < len(encoded) <= 4 * ((limit + 2) // 3):
            raise ValueError
        payload = base64.b64decode(encoded, validate=True)
        if not 0 < len(payload) <= limit:
            raise ValueError
        return payload
    finally:
        page.remove_listener("popup", opened)
        try:
            for popup in popups:
                with suppress(site.Error):
                    await popup.close()
            if any(not popup.is_closed() for popup in popups):
                raise site.PortalError("profile_unverified")
        finally:
            await context.unroute("**/*", guard)


async def _read(session, page, account, profile, section, index):
    initial = await online._cards(page, section, profile)
    heading, tab, selector = online._CARDS[section]
    args = {"name": profile, "heading": heading, "tab": tab, "selector": selector}
    cards = page.locator('[class*="App__inner___"]:visible').locator(selector + ":visible")
    rows = initial["rows"]

    async def check_rows():
        # Scrolling to the selected button can load additional rows. Require every
        # previous row, in its original order, and verify all appended owners too.
        nonlocal rows
        if not site.on_host(page, site.PORTAL):
            raise site.PortalError("profile_unverified")
        data = await page.evaluate(online._TIMELINE, args)
        if (
            not data
            or not rows
            or data["total"] != data["matched"]
            or len(data["rows"]) != data["total"]
            or await cards.count() != data["total"]
            or not site.on_host(page, site.PORTAL)
            or not session.active
            or not session.dashboard
            or session.page is not page
            or session.profile != profile
            or session.account != account
            or monotonic() >= session.deadline
        ):
            raise site.PortalError("profile_unverified")
        current = [collector._redact(row) for row in data["rows"]]
        if current[: len(rows)] != rows:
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
        if len(rows) == count:
            return {"status": "invalid_index", "total": count}, None
    button = (
        cards.nth(index)
        .locator("button[role=link]:visible")
        .filter(has_text=online._exact("לצפייה"))
    )
    if await button.count() != 1 or not await button.evaluate("""el =>
        el.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
        el.innerText.trim()==='לצפייה' && !el.hasAttribute('formaction') &&
        !el.closest('a,nav,aside,footer,form,[hidden],[inert],[aria-hidden=true],'+
          '[aria-busy=true],[aria-disabled=true],:disabled,[download]')"""):
        return {"status": "no_attachment", "total": len(rows)}, None
    await check_rows()
    payload = await _fetch(page, button, check_rows)
    await check_rows()
    return {"total": len(rows)}, payload


async def save_attachment(session, section, index) -> dict:
    """Complete an owner-initiated read and return to the verified dashboard before saving."""
    if type(index) is not int or not 0 <= index < 100:
        return {"status": "invalid_index"}
    if section not in ("referrals", "certificates"):
        return {"status": "unsupported_section"}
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
                result, payload = await _read(session, page, account, profile, section, index)
        finally:
            try:
                async with asyncio.timeout(40):
                    if (
                        not site.on_host(page, site.PORTAL)
                        or await online.open_latest(page, account) != profile
                        or not await reports._verified(session, page, account, profile)
                    ):
                        raise site.PortalError("profile_unverified")
            except Exception:  # noqa: BLE001 - any restoration failure must block archiving.
                raise site.PortalError("profile_unverified") from None
        if payload is not None:
            result.update(documents.index_pdf(account, profile, payload, section))
        return result
    except records.OwnerMismatch:
        return {"status": "archive_owner_mismatch"}
    except archive.ArchiveError:
        return {"status": "archive_unavailable"}
    except site.PortalError as exc:
        if str(exc) in {"profile_unverified", "ambiguous_section"}:
            return {"status": "profile_unverified"}
        return {"status": "read_failed"}
    except Exception:  # noqa: BLE001 - suppress browser diagnostics, URLs and document contents.
        return {"status": "read_failed"}
