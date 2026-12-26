"""Read-only support for the signed-in Online dashboard and its results cards."""

from __future__ import annotations

import asyncio
import hmac
import re

from playwright.async_api import Error
from playwright.async_api import TimeoutError as BrowserTimeout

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
    "appointments": ("תורים", "תורים עתידיים"),
    "doctor_requests": ("בקשות", "כל הבקשות וההודעות מהרופאים/ות"),
    "medications": ("תיק רפואי", "תרופות ומרשמים"),
    "vaccines": ("תיק רפואי", "חיסונים"),
    "visits": ("תיק רפואי", "סיכומי ביקור"),
    "referrals": ("תיק רפואי", "הפניות אישורים ודפי מידע"),
    "certificates": ("תיק רפואי", "הפניות אישורים ודפי מידע"),
    "allergies": ("תיק רפואי", "רגישות לתרופות"),
    "prescriptions": ("תיק רפואי", "תרופות ומרשמים"),
    "commitments": ("החזרים", "כל הבקשות"),
    "reimbursements": ("החזרים", "כל הבקשות"),
}

_EMPTY_HEADINGS = {
    "appointments": "תורים עתידיים",
    "allergies": "רגישות לתרופות",
    "prescriptions": "התרופות והמרשמים שלך",
    "commitments": "החזרים אישורים והתחייבויות",
    "reimbursements": "החזרים אישורים והתחייבויות",
}
_PRESCRIPTIONS_TAB = '[class*="LobbyHeader__tabsWrap"]'
_VALID_RX = "מרשמים בתוקף"

# A missing list says nothing about a patient's health. Only recognize the
# explicit, section-specific notices in a stable owner view. Never open a
# request dropdown, select a different member, or respond to a consent prompt.
_EMPTY = r"""({section,name,heading,tab,before})=>{
 const shown=e=>e.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
   !e.closest('[hidden],[inert],[aria-hidden=true]')
 const all=(root,sel)=>[...root.querySelectorAll(sel)].filter(shown)
 const one=(root,sel)=>{const found=all(root,sel);return found.length===1?found[0]:null}
 const text=e=>{
   if(!e)return ''
   if(e.nodeType===Node.TEXT_NODE)return e.data
   if(e.nodeType!==Node.ELEMENT_NODE || !shown(e) ||
      e.matches('script,style,template,input,select,textarea,svg'))return ''
   return [...e.childNodes].filter(n=>!n.matches?.('button,a,[role=button],nav,aside,footer'))
      .map(text).join(' ').replace(/\s+/g,' ').trim()
 }
 const root=one(document,'[class*="App__inner___"]')
 const greeting=one(document,'[class*="TimeGreetingText-module__name"]')
 if(!root || !name || text(greeting)!==name || text(one(root,'h1'))!==heading ||
    root.closest('form,[aria-busy=true],nav,aside,footer') || greeting.closest('[aria-busy=true]') ||
    all(document,'dialog,[role=dialog],[role=alertdialog],[aria-modal=true]').length ||
    all(root,'form,[role=form],[aria-busy=true],progress,[role=progressbar],input[type=checkbox],'+
      '[class*="consent" i],[class*="spinner" i],[class*="loader" i],'+
      '[class*="loading" i]:not([class*="lazyLoadingList" i])').length)return false
 if(section==='prescriptions'){
   const tabs=one(root,'[class*="LobbyHeader__tabsWrap"]')
   if(!tabs || all(tabs,'a').filter(e=>text(e)===tab).length!==1)return false
   if(before)return true
   if(text(one(tabs,'li.active a'))!==tab)return false
 }
 const rows='tr,article,dl,li,[role=row],[role=listitem],[class*="__listitem" i],'+
     '[class*="__row" i],[class*="__timelineRow" i],[class*="__SideStripe"]'
 if(all(root,rows).some(e=>!e.closest('nav,[class*="LobbyHeader__tabsWrap"]')))return false
 if(section==='appointments'){
   // This introduction does not prove that the owner has no appointments.
   // Inspect the permission button as text only. Never activate it.
   const intro='באפשרותך לצפות בכל התורים העתידיים שנקבעו עבורך. לעריכה או ביטול יש ללחוץ על פרטי התור'
   const notice='למתן הרשאה להעברה פרטי תורים מגופי קבוצת מכבי יש'
   if(all(root,rows+',a,ul,ol,table,iframe,frame,object,embed,[role=link],[role=list],'+
      'nav,aside,footer,[role=navigation],[role=table],[role=grid],[class*="card" i],'+
      'input,select,textarea,[role=button]:not(button)').length)
      return false
   const secondary=one(root,'span[class*="FutureAppointments__secondaryTitle"]')
   const permission=one(root,'button')
   const label=text(permission)
   if(!secondary || !permission || !['ללחוץ כאן','לחץ כאן'].includes(label) ||
      (permission.ariaLabel && permission.ariaLabel.trim()!==label))return false
   const visible=root.innerText.replace(/\s+/g,' ').trim()
   const expected=[heading,intro,notice].join(' ')
   return text(secondary)===notice &&
      !!(secondary.compareDocumentPosition(permission) & Node.DOCUMENT_POSITION_FOLLOWING) &&
      (visible===expected+label || visible===expected+' '+label)
 }
 const outside='nav,aside,footer,button,a,[role=button],[role=navigation],[role=link]'
 const panel=one(root,section==='allergies'?'[class*="NoSensitivities__wrap"]':
   section==='prescriptions'?'[class*="NoMedicationsResults__noMedswrap"]':
   '[class*="StatusRequest__wrapStatusReq"]')
 if(!panel || panel.closest(outside))return false
 if(section==='allergies'){
   const notice=one(panel,'h2')
   return !!notice && !notice.closest(outside) && text(notice)==='לא מעודכנת רגישות לתרופות'
 }
 if(section==='prescriptions')return text(panel).includes('לא נמצאו תוצאות')
 const filter=one(panel,'button[class*="module__link"]')
 if(text(filter)!=='כל הבקשות')return false
 const message='לא נמצאו בקשות או אישורי תרופות מהשנה האחרונה'
 return [...panel.childNodes].some(n=>n.nodeType===Node.TEXT_NODE && text(n).trim()===message) ||
   all(panel,'div,p,span,h2,h3,strong').some(e=>!e.closest(outside) && text(e)===message)
}"""


async def _empty_card(page, section, profile):
    heading = _EMPTY_HEADINGS[section]
    await _navigate(page, *SUPPORTED_CARDS[section])
    root = page.locator('[class*="App__inner___"]:visible')
    await root.locator("h1:visible").filter(has_text=_exact(heading)).wait_for(timeout=15000)
    await site.settle(page)
    args = {"section": section, "name": profile, "heading": heading, "tab": _VALID_RX}
    if not site.on_host(page, site.PORTAL):
        raise site.PortalError("profile_unverified")
    if section == "prescriptions":
        if not await page.evaluate(_EMPTY, {**args, "before": True}):
            raise site.PortalError("section_unverified")
        tabs = root.locator(_PRESCRIPTIONS_TAB)
        if not await tabs.locator("li.active a:visible").filter(has_text=_exact(_VALID_RX)).count():
            await _click(page, tabs.locator("a:visible").filter(has_text=_exact(_VALID_RX)))
            await site.settle(page)
    if not site.on_host(page, site.PORTAL) or not await page.evaluate(_EMPTY, args):
        raise site.PortalError("no_readable_rows")
    if section == "appointments":
        # A delayed list may replace the notice once data arrives.
        await asyncio.sleep(0.75)
        await site.settle(page)
        if not site.on_host(page, site.PORTAL) or not await page.evaluate(_EMPTY, args):
            raise site.PortalError("no_readable_rows")
    if not site.on_host(page, site.PORTAL):
        raise site.PortalError("profile_unverified")
    return {"rows": [], "pages": 1, "truncated": True, "observed_empty": section}


async def _cards(page, section, profile, *, expand=False):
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
    return await _timeline(page, profile, heading, tab, selector, expand)


async def _timeline(page, profile, heading, tab, selector, expand):
    """Scroll a bounded number of times. Verify new and previously loaded cards together."""
    cards = page.locator(selector + ":visible")
    await cards.first.wait_for(timeout=12000)
    args = {"name": profile, "heading": heading, "tab": tab, "selector": selector}
    rows = []
    pages = 0
    while True:
        if not site.on_host(page, site.PORTAL):
            raise site.PortalError("profile_unverified")
        data = await page.evaluate(_TIMELINE, args)
        if not data or not data["total"] or not site.on_host(page, site.PORTAL):
            raise site.PortalError("no_readable_rows")
        if (
            data["matched"] != data["total"]
            or len(data["rows"]) != data["total"]
            or data["rows"][: len(rows)] != rows
        ):
            raise site.PortalError("ambiguous_section")
        if data["rows"] == rows:
            break
        rows = data["rows"]
        pages += 1
        if sum(len(row.encode()) for row in rows) > collector._MAX_BYTES:
            raise site.PortalError("section_too_large")
        if not expand or pages >= collector._MAX_PAGES:
            break
        await cards.nth(len(rows) - 1).scroll_into_view_if_needed(timeout=4000)
        try:
            await cards.nth(len(rows)).wait_for(timeout=3000)
        except BrowserTimeout:
            pass  # Recheck for changes or a profile switch even on the last page.
        await site.settle(page)
    return {"rows": [collector._redact(row) for row in rows], "pages": pages, "truncated": True}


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
    elif section == "imaging":
        from . import imaging

        result = await imaging.collect(session)
    elif section in SUPPORTED_CARDS:
        try:
            if section in _EMPTY_HEADINGS:
                if await open_latest(page, session.account) != session.profile:
                    raise site.PortalError("profile_unverified")
                result = await _empty_card(page, section, session.profile)
            else:
                result = await _cards(page, section, session.profile, expand=True)
        finally:
            try:
                restored = await open_latest(page, session.account)
            except (Error, site.PortalError):
                restored = None
            if not restored or restored != session.profile:
                raise site.PortalError("profile_unverified")
    else:
        raise site.PortalError("section_unavailable")
    if (not result["rows"] and result.get("observed_empty") != section) or sum(
        len(row.encode()) for row in result["rows"]
    ) > collector._MAX_BYTES:
        raise site.PortalError("no_readable_rows")
    return result


async def logout(page):
    target = page.locator('header a[class*="Logout__iconText"]:visible').filter(
        has_text=_exact("התנתקות")
    )
    await _click(page, target)
    await site.settle(page)
