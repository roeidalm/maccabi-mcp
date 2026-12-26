"""Read the signed-in portal's latest-results cards. Never infer a full history."""

import re
from datetime import date
from html import escape

from maccabi_mcp.labs import _iso_day, _text

_READ_LATEST = r"""() => {
 const shown = el => el.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
   !el.closest('[aria-hidden=true],[hidden],[inert],[aria-busy=true]');
 const all = (root, sel) => [...root.querySelectorAll(sel)].filter(shown);
 const one = (root, sel) => {const list=all(root,sel); return list.length===1?list[0]:null};
 const clean = el => {
   if (el.nodeType===Node.TEXT_NODE) return el.data;
   if (el.nodeType!==Node.ELEMENT_NODE || !shown(el) ||
       el.matches('button,input,textarea,select,script,style,template,[role=button]')) return '';
   return [...el.childNodes].map(clean).join(' ').trim();
 };
 const text = (root, sel) => {const el=one(root,sel);return el?clean(el):""};
 const panel = one(document, '[class*="TestsResults__wrap___"]');
 if (!panel || text(panel,'h1') !== 'תוצאות בדיקות' ||
    text(panel,'[class*="TestsResults__tabsWrap"] li.active a') !== 'תוצאות מעבדה אחרונות') return null;
 const root=one(panel,'[class*="Results__lasttests"]');
 if (!root) return null;
 return all(root,'[class*="ResultsRow__testItemLine"]').filter(row =>
    !row.closest('nav,aside,footer,button,form,[role=button],[role=navigation]') &&
    !row.querySelector('[class*="ResultsRow__testItemLine"]')).map(row=>{
  const name=text(row,'[class*="ResultsRow__tNameNdate"] [class*="ResultsRow__bold500"]');
  const day=text(row,'[class*="ResultsRow__tNameNdate"] [class*="ResultsRow__labDate"]');
  let value='', unit='';
  const scale=one(row,'[class*="ResultsRow__scalaContent"]');
  const content=one(row,'[class*="ResultsRow__content___"]');
  const leaves=(node,sel)=>all(node,sel).filter(e=>!e.children.length &&
      !e.closest('button,nav,aside,footer,form,[role=button],[role=navigation]'))
      .map(e=>e.innerText.trim()).filter(Boolean);
  const number=t=>/^[<>≤≥=]?\s*-?\d+(?:[.,]\d+)?$/.test(t);
  if(scale && !content){
    const vals=leaves(scale,'div'), spans=leaves(scale,'span');
    if(vals.length===1 && number(vals[0]) && spans.length>=2 && spans.slice(0,2).every(number)){
      value=vals[0];
      if(spans.length===3 && !number(spans[2])) unit=spans[2];
    }
  }else if(content && !scale){
    const spans=leaves(content,'span');
    if(spans.length===2 && number(spans[1]) && !number(spans[0])){
      value=spans[1];unit=spans[0];
    }else if(spans.length===1 && text(content,'[class*="ResultRowContent__contentLtr"]')===spans[0]){
      value=spans[0];
    }
  }
  return {name,day,value,unit};
 });
}"""


def normalize_latest(entries):
    rows = []
    skipped = 0
    for entry in entries:
        day = _text(entry.get("day"))
        if re.fullmatch(r"\d\d/\d\d/\d\d", day):
            year = 2000 + int(day[-2:])
            if year > date.today().year:
                year -= 100
            day = day[:-2] + str(year)
        day = _iso_day(day)
        name = _text(entry.get("name"))
        if (
            not day
            or day > date.today().isoformat()
            or not name
            or len(name) > 256
            or re.search(r"\d{8,}", name)
        ):
            skipped += 1
            continue
        pairs = {"name": name, "date": day}
        for key in ("value", "unit"):
            val = _text(entry.get(key))
            if val and len(val) <= 100 and not re.search(r"\d{8,}", val):
                pairs[key] = val
        rows.append(
            "<dl>"
            + "".join(f"<dt>{k}</dt><dd>{escape(v)}</dd>" for k, v in pairs.items())
            + "</dl>"
        )
    return {"rows": rows, "truncated": True, "skipped_rows": skipped, "pages": 1}
