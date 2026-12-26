"""Classify the login screen using only visible, public labels.

Never return a page, a phone number, an input value or site diagnostics.
"""

from __future__ import annotations

import asyncio
import re
from time import monotonic

from playwright.async_api import Error

_FIELDS = (
    "input:is([type=text],[type=number],[type=tel],[type=password],:not([type]))"
    ":visible:not(:disabled):not([readonly]):not([aria-hidden=true])"
)
_SEND = re.compile(
    r"^(?:שליחת (?:ה?קוד|SMS)|שלחו לי (?:את )?ה?קוד|קבלת (?:ה?קוד|SMS)|"
    r"שלח(?:ו)? (?:לי )?קוד(?: חד.?פעמי)?|שליחת קוד חד.?פעמי|שלחו לי SMS|"
    r"אישור ושליחת (?:ה?קוד|SMS)|שלחו קוד|שלחו אליי קוד|שליחת מסרון)$"
)


async def code_fields(page):
    fields = page.locator(_FIELDS)
    count = await fields.count()
    if count != 1 and not 4 <= count <= 8:
        return None
    ok = await fields.evaluate_all(r"""els => {
      const body = document.body.innerText.replace(/\s+/g," ");
      const context = /(?:הקל[י]?ד|הז[ני]|להזין|שלח[נת]|נשלח|שלחנו|קיבל[תנו]|הכנס).{0,52}קוד|(?:קוד.{0,25}(?:שנשלח|שקיבלת|אימות|זיהוי|ספרות))/.test(body);
      return els.length && els.every(el => {
        const label = [el.ariaLabel, el.placeholder, el.name, el.id, el.title,
                       ...[...(el.labels||[])].map(x=>x.innerText)].join(" ");
        if (/תעודת זהות|מספר טלפון|טלפון נייד|identity|phoneNumber/i.test(label)) return false;
        if (el.closest('[inert],[aria-hidden=true]')) return false;
        if (els.length>1) return el.maxLength===1 && context;
        return el.autocomplete==="one-time-code" || /(?:קוד|otp|verificationCode)/i.test(label)
            || (context && el.maxLength>=4 && el.maxLength<=8);
      });
    }""")
    return fields if ok else None


async def challenge(page, method, *, timeout=15):
    from .portal import PORTAL, PortalError, on_host, require_login_page

    end = monotonic() + timeout
    sent = False
    while monotonic() < end:
        if on_host(page, PORTAL):
            return {"status": "verifying"}
        await require_login_page(page)
        try:
            if await code_fields(page):
                return {"status": "otp_required"}
            text = " ".join((await page.locator("body").inner_text(timeout=2000)).split())
            if re.search(r"נחסמ|יותר מדי ניסיונות|חרגת ממספר|מיצית את מספר", text):
                raise PortalError("sign_in_blocked")
            if method == "push":
                if re.search(r"אשרו את|לאשר את|ממתינים לאישור|שלחנו.{0,25}(?:הודעה|בקשה)", text):
                    return {"status": "approve_on_phone"}
                if re.search(r"לא ניתן.{0,35}(?:מהירה|מכשיר)|אינה נתמכת|לא נתמך|אין תמיכה", text):
                    raise PortalError("phone_approval_unavailable")
            if method == "sms" and not sent:
                buttons = page.get_by_role("button", name=_SEND)
                if (
                    await buttons.count() == 1
                    and await buttons.is_enabled()
                    and await buttons.evaluate("""el => el.tagName === 'BUTTON' &&
                        !el.closest('[inert],[aria-hidden=true]') &&
                        (!el.form || new URL(el.form.action,location.href).origin===location.origin) &&
                        !el.hasAttribute('formaction')""")
                ):
                    await require_login_page(page)
                    sent = True
                    await buttons.click()
        except Error:
            pass
        await asyncio.sleep(0.35)
    if method == "push":
        return {"status": "awaiting_phone_redirect"}
    raise PortalError("sms_screen_unrecognized")
