"""Read the comparison view of an owner-verified lab list, one visible control at a time."""

import asyncio
from time import monotonic

from . import latest, online, records
from . import portal as site

_ROWS = '[class*="Results__lasttests"] [class*="ResultsRow__testItemLine"]:visible'
_COMPARE = 'button[class*="ResultsRow__compair"]:visible'
_RETURN = 'button[class*="Comparision__topBtn___"]:visible'
_HISTORY = r"""({name,owner})=>{
 const shown=e=>e.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
  !e.closest('[hidden],[aria-hidden=true],[aria-busy=true],[inert],aside,nav,form,footer')
 const all=(root,sel)=>[...root.querySelectorAll(sel)].filter(shown)
 const one=(root,sel)=>{const found=all(root,sel);return found.length===1?found[0]:null}
 const read=(root,sel)=>one(root,sel)?.innerText.trim() || ''
 const greeting=read(document,'[class*="TimeGreetingText-module__name"]')
 const title=read(document,'[class*="Comparision__testCompareHeadline"]')
 const panel=one(document,'[class*="Comparision__resultsWrapper"]')
 const offset=title.indexOf(name)
 if(!panel || greeting!==owner || !name || offset<0)return null
 if((offset>0 && /[\p{L}\p{N}]/u.test(title[offset-1])) ||
   /[\p{L}\p{N}]/u.test(title[offset+name.length]||''))return null
 const number=t=>/^[<>≤≥=]?\s*-?\d+(?:[.,]\d+)?$/.test(t)
 return all(panel,'[class*="ResultRow__rowWrapper"]').map(row=>{
   const day=read(row,'[class*="ResultRow__labDate"]')
   let value='',unit=''
   const scale=one(row,'[class*="ResultRow__scalaContent"]')
   const content=one(row,'[class*="ResultRow__content___"]')
   if(scale&&!content){
     const v=read(scale,'[class*="module__result___"]')
     if(number(v)){value=v;unit=read(scale,'[class*="module__unit___"]')}
   }else if(content&&!scale){
     const fields=all(content,'span').filter(e=>!e.children.length).map(e=>e.innerText.trim()).filter(Boolean)
     if(fields.length===2 && number(fields[1]) && !number(fields[0])){
       value=fields[1];unit=fields[0]
     }else if(fields.length===1 && read(content,'[class*="ResultRowContent__contentLtr"]')===fields[0])value=fields[0]
   }
   return {name,day,value,unit}
 })
}"""


async def _ready(page, session):
    await page.locator(_ROWS).first.wait_for(timeout=28000)
    if (
        not session.active
        or not await session.verify()
        or await online.verified_member(page, session.account) != session.profile
    ):
        raise site.PortalError("profile_unverified")


async def one_test(page, session, index):
    await _ready(page, session)
    row = page.locator(_ROWS).nth(index)
    button = row.locator(_COMPARE)
    if await button.count() != 1 or not await button.is_enabled():
        return []
    name = (
        await row.locator(
            '[class*="ResultsRow__tNameNdate"] [class*="ResultsRow__bold500"]:visible'
        ).inner_text(timeout=6000)
    ).strip()
    day = (
        await row.locator('[class*="ResultsRow__labDate"]:visible').inner_text(timeout=2500)
    ).strip()
    if not name or not day:
        return []
    await online._click(page, button)
    try:
        await page.locator(
            '[class*="Comparision__resultsWrapper"] [class*="ResultRow__labDate"]:visible'
        ).first.wait_for(timeout=24000)
        if not site.on_host(page, site.PORTAL):
            raise site.PortalError("profile_unverified")
        values = await page.evaluate(_HISTORY, {"name": name, "owner": session.profile})
        if not site.on_host(page, site.PORTAL):
            raise site.PortalError("profile_unverified")
        if not values or not any(v["day"] == day for v in values):
            return []
        return values
    finally:
        if site.on_host(page, site.PORTAL):
            await online._click(page, page.locator(_RETURN))
            await _ready(page, session)


async def history_step(session, index: int) -> dict:
    """Commit one visible comparison under the owner service's request lock."""
    if type(index) is not int or index < 0:
        return {"status": "invalid_index"}
    if not session.dashboard or not session.page:
        return {"status": "unsupported_layout"}
    snapshot = records.check_profile(session.account, session.profile)
    page = session.page
    try:
        async with asyncio.timeout(115):
            await _ready(page, session)
            rows = await page.evaluate(latest._READ_LATEST)
            if not rows or len(rows) != await page.locator(_ROWS).count():
                raise site.PortalError("unsupported_layout")
            if index >= len(rows):
                return {"status": "invalid_index", "total": len(rows)}
            if not latest.normalize_latest(rows)["rows"]:
                raise site.PortalError("no_readable_rows")
            values = await one_test(page, session, index)
            if (
                not session.active
                or session.page is not page
                or not await session.verify()
                or monotonic() >= session.deadline
            ):
                raise site.PortalError("profile_unverified")
            # If the list reordered while reading, never merge a different test's history.
            if values and (
                any(v["name"] != rows[index]["name"] for v in values)
                or not any(v["day"] == rows[index]["day"] for v in values)
            ):
                raise site.PortalError("history_changed")
    except TimeoutError:
        await session.close()
        return records.note_failure(snapshot, "labs", "read_failed")
    section = latest.normalize_latest(rows + values)
    section["pages"] = 1 + int(bool(values))
    section["truncated"] = True
    if sum(len(row.encode()) for row in section["rows"]) > site.collector._MAX_BYTES:
        raise site.PortalError("section_too_large")
    outcome = records.store(snapshot, "labs", section)
    if outcome["status"] == "limited":
        session.deadline = monotonic() + site.IDLE_SECONDS
    return {
        "status": outcome["status"],
        "total": len(rows),
        "compared": bool(values),
        "stored_rows": outcome["stored_rows"],
    }
