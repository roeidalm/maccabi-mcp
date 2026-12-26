"""Read-only support for the signed-in Online dashboard and its results cards."""

from __future__ import annotations

import hmac
import re

from playwright.async_api import Error

from . import collector, latest
from . import portal as site

_MENU = 'button[class*="Navigation__buttonExpand"]:visible'
_LINK = 'a[class*="Navigation__navLink"]:visible'
_LABS_TAB = '[class*="TestsResults__tabsWrap"] a:visible'
_MEMBER = r"""() => {
 const one=(root,sel)=>{
   const matches=[...root.querySelectorAll(sel)].filter(e=>
    e.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
    !e.closest('[hidden],[inert],[aria-hidden=true],[aria-busy=true]'));
   return matches.length===1?matches[0]:null;
 };
 const results=one(document,'[class*="TestsResults__wrap___"]');
 if (!results || one(results,'h1')?.innerText.trim()!=='תוצאות בדיקות' ||
    one(results,'[class*="TestsResults__tabsWrap"] li.active a')?.innerText.trim()!=='תוצאות מעבדה אחרונות') return null;
 const badge=one(results,'[class*="AddNameAndId__wrapFromLobby"]');
 if (!badge) return null;
 const name=one(badge,'span[class*="AddNameAndId__memberName"]')?.innerText.trim();
 const id=one(badge,'span[class*="AddNameAndId__memberID"]')?.innerText.trim();
 return name && name.length<=80 && !/[\r\n\d]/.test(name) && /^\d{9}$/.test(id) ? [name,id] : null;
}"""


async def verified_member(page, account):
    """Authenticate the displayed owner against the original account, even for namesakes."""
    if not account or not site.on_host(page, site.PORTAL):
        return None
    result = await page.evaluate(_MEMBER)
    if not result or not site.on_host(page, site.PORTAL):
        return None
    name, identifier = result
    tag = hmac.digest(bytes.fromhex(account["salt"]), identifier.encode("ascii"), "sha256").hex()
    return name if hmac.compare_digest(tag, account["tag"]) else None


async def has_dashboard(page):
    return (
        site.on_host(page, site.PORTAL)
        and await page.locator('header a[class*="Logout__iconText"]:visible').count() == 1
        and await page.locator(_MENU).filter(has_text=re.compile(r"^\s*תיק רפואי\s*$")).count() == 1
    )


async def _click(page, target):
    if (
        not site.on_host(page, site.PORTAL)
        or await target.count() != 1
        or not await target.evaluate("""e=>
      !e.closest('form,[inert],[aria-hidden=true],[aria-disabled=true],:disabled,[download]') &&
      !e.hasAttribute('formaction') && (e.tagName==='BUTTON' || (e.tagName==='A' &&
      (!e.getAttribute('href') || new URL(e.href,location.href).origin===location.origin)))""")
    ):
        raise site.PortalError("unsafe_or_ambiguous_control")
    await target.click(timeout=5000)


def _exact(text):
    return re.compile(r"^\s*" + re.escape(text) + r"\s*$")


async def _navigate(page, group, label):
    target = page.locator(_LINK).filter(has_text=_exact(label))
    if not await target.count():
        await _click(page, page.locator(_MENU).filter(has_text=group))
        await target.wait_for(timeout=6000)
    await _click(page, target)


async def open_latest(page, account):
    if not account or not await has_dashboard(page):
        return None
    if not await page.locator(_LABS_TAB).count():
        await _navigate(page, "תיק רפואי", "תוצאות בדיקות")
    tab = page.locator(_LABS_TAB).filter(has_text=_exact("תוצאות מעבדה אחרונות"))
    await tab.wait_for(timeout=15000)
    if not await verified_member(page, account):
        await _click(page, tab)
    await page.locator('[class*="AddNameAndId__memberID"]:visible').wait_for(timeout=15000)
    return await verified_member(page, account)


_TIMELINE = r"""({name,heading,tab,selector})=>{
 const shown=e=>e.checkVisibility({visibilityProperty:true,opacityProperty:true})&&!e.closest('[hidden],[inert],[aria-hidden=true],[aria-busy=true]')
 const all=(root,sel)=>[...root.querySelectorAll(sel)].filter(shown)
 const unique=(root,sel)=>{const nodes=all(root,sel);return nodes.length===1?nodes[0]:null}
 const greeting=unique(document,'[class*="TimeGreetingText-module__name"]')
 const root=unique(document,'[class*="App__inner___"]')
 if(!root || greeting?.innerText.trim()!==name || unique(root,'h1')?.innerText.trim()!==heading) return null
 if(tab && unique(root,'[class*="tabsWrap"] li.active a')?.innerText.trim()!==tab)return null
 const text=el=>{
   if(el.nodeType===Node.TEXT_NODE)return el.data
   if(el.nodeType!==Node.ELEMENT_NODE||!shown(el)||el.matches('a,button,svg,input,select,form,script,style,textarea,[role=button],nav,aside,footer'))return ''
   if(el.innerText.trim()===name)return ''
   return [...el.childNodes].map(text).filter(Boolean).join(' ').replace(/\s+/g,' ').trim()
 }
 const rows=all(root,selector)
 const verified=rows.filter(el=>{
    const stripes=all(el,'[class*="__SideStripe"]')
    const person=all(el,'div,span').filter(e=>!e.children.length&&e.innerText.trim()===name)
    if(person.length!==1 || stripes.length!==1||!stripes[0].classList.contains('color-0'))return false
    if(heading==='החיסונים שלי'&&!person[0].matches('[class*="__loggedMem"]'))return false
    return true
 })
 const read=row=>heading==='בקשות והודעות מרופאים/ות'?['wrapFirstLine','wrapSecondLine','wrapThirdLine'].map(key=>unique(row,'[class*="TimeLineItems__'+key+'___"]')).filter(Boolean).map(text).filter(Boolean).join(' '):text(row)
 return {total:rows.length, matched:verified.length,rows:verified.map(read).filter(t=>t&&t.length<=1200)}
}"""
_CARDS = {
    "doctor_requests": ("בקשות והודעות מרופאים/ות", "", '[class*="module__listitem"]'),
    "vaccines": ("החיסונים שלי", "", '[class*="TimelineRow__timelineRow"]'),
    "medications": (
        "התרופות והמרשמים שלך",
        "כל התרופות",
        '[class*="MedicationsTimelineRow__timelineRow"]',
    ),
    "visits": (
        "סיכומי ביקור",
        "",
        '[class*="PastVisitsTimeline__lazyLoadingList"] [class*="module__listitem"]',
    ),
    "referrals": ("הפניות ומסמכים נוספים", "הפניות", '[class*="module__listitem"]'),
    "certificates": ("הפניות ומסמכים נוספים", "אישורים", '[class*="module__listitem"]'),
}


SUPPORTED_CARDS = {
    "doctor_requests": ("בקשות", "כל הבקשות וההודעות מהרופאים/ות"),
    "medications": ("תיק רפואי", "תרופות ומרשמים"),
    "vaccines": ("תיק רפואי", "חיסונים"),
    "visits": ("תיק רפואי", "סיכומי ביקור"),
    "referrals": ("תיק רפואי", "הפניות אישורים ודפי מידע"),
    "certificates": ("תיק רפואי", "הפניות אישורים ודפי מידע"),
}


async def _cards(page, section, profile):
    heading, tab, selector = _CARDS[section]
    await _navigate(page, *SUPPORTED_CARDS[section])
    await (
        page.locator('[class*="App__inner___"] h1:visible')
        .filter(has_text=_exact(heading))
        .wait_for(timeout=15000)
    )
    if tab and (
        not await page.locator('[class*="tabsWrap"] li.active a:visible')
        .filter(has_text=_exact(tab))
        .count()
    ):
        await _click(
            page, page.locator('[class*="tabsWrap"] a:visible').filter(has_text=_exact(tab))
        )
    await site.settle(page)
    if not site.on_host(page, site.PORTAL):
        raise site.PortalError("profile_unverified")
    await page.locator(selector).first.wait_for(timeout=7000)
    data = await page.evaluate(
        _TIMELINE, {"name": profile, "heading": heading, "tab": tab, "selector": selector}
    )
    if not data or not data["total"] or not site.on_host(page, site.PORTAL):
        raise site.PortalError("no_readable_rows")
    if data["matched"] != data["total"] or len(data["rows"]) != data["total"]:
        raise site.PortalError("ambiguous_section")
    return {"rows": [collector._redact(row) for row in data["rows"]], "pages": 1, "truncated": True}


async def collect(session, section):
    """Return to the ID-bearing badge after each page before committing its results."""
    page = session.page
    if not session.active or not await session.verify():
        raise site.PortalError("profile_unverified")
    if section == "labs":
        await page.locator(
            '[class*="Results__lasttests"] [class*="ResultsRow__testItemLine"]:visible'
        ).first.wait_for(timeout=15000)
        await site.settle(page)
        entries = await page.evaluate(latest._READ_LATEST)
        if not entries or not await session.verify():
            raise site.PortalError("no_readable_rows")
        result = latest.normalize_latest(entries)
    elif section in SUPPORTED_CARDS:
        try:
            result = await _cards(page, section, session.profile)
        finally:
            try:
                restored = await open_latest(page, session.account)
            except (Error, site.PortalError):
                restored = None
            if not restored or restored != session.profile:
                raise site.PortalError("profile_unverified")
    else:
        raise site.PortalError("section_unavailable")
    if (
        not result["rows"]
        or sum(len(row.encode()) for row in result["rows"]) > collector._MAX_BYTES
    ):
        raise site.PortalError("no_readable_rows")
    return result


async def logout(page):
    target = page.locator('header a[class*="Logout__iconText"]:visible').filter(
        has_text=_exact("התנתקות")
    )
    await _click(page, target)
    await site.settle(page)
