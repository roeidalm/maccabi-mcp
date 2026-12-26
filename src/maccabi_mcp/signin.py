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
        if (el.form && new URL(el.form.action,location.href).origin!==location.origin) return false;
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
                        !el.closest('[inert],[aria-hidden=true],.otpForm,#sendAgain') &&
                        !el.matches('#sendOtp,#sendOtpMobile') &&
                        ![...document.querySelectorAll('#otp-input,input[autocomplete=one-time-code]')]
                            .some(input => input.checkVisibility({visibilityProperty:true})) &&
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


_VERIFY = re.compile(
    r"^(?:המשך|אישור|כניסה(?: למכבי(?: Online)?| לאזור האישי)?|"
    r"אימות(?: ה?קוד)?|אישור ה?קוד|אשר|התחברות|אישור וכניסה|כניסה למערכת|"
    r"Continue|Verify|Sign in|Log in|Next)$",
    re.IGNORECASE,
)


async def verify_button(page, fields):
    """Resolve an accessible name, including the arrow on the verification screen."""
    from .portal import PortalError

    # The desktop control is labelled like a request to send a code. It
    # verifies the entered code only when paired with this exact OTP field.
    if not fields:
        return None
    if await page.locator("#otp-input, #sendOtp").count():
        if await fields.count() != 1 or not await fields.evaluate("""el =>
            el.matches('input#otp-input[autocomplete=one-time-code][maxlength="6"]')
            && !!el.closest('.otpForm') && !el.form
            && document.querySelectorAll('#otp-input').length === 1
        """):
            return None
        candidate = page.locator('button#sendOtp[aria-label="שלח קוד"]:visible')
        count = await candidate.count()
        if count == 1 and not await candidate.evaluate("""el =>
            !el.form && !el.closest('#sendAgain') &&
            document.querySelectorAll('#sendOtp').length === 1 &&
            el.closest('.otpForm') === document.querySelector('#otp-input')?.closest('.otpForm')
        """):
            return None
    else:
        # Older layouts with a real form can have an accessible button name
        # or a single default submit control. Never guess a page-wide icon.
        form = fields.first.locator("xpath=ancestor::form[1]")
        if not await form.count():
            return None
        candidate = form.get_by_role("button", name=_VERIFY)
        count = await candidate.count()
        if not count:
            candidate = form.locator(
                "button[type=submit]:visible, input[type=submit]:visible, button:not([type]):visible"
            )
            count = await candidate.count()
    if not count:
        return None
    if count != 1 or not await candidate.evaluate(r"""el => {
        const words = [el.ariaLabel, el.title, el.textContent, el.className,
            el.name, el.id, el.getAttribute('value'), el.querySelector('img')?.alt,
            ...(el.ariaLabelledByElements || []).map(x => x.textContent)].join(' ');
        return (el.tagName === 'BUTTON' || (el.tagName === 'INPUT' && el.type === 'submit')) &&
            !el.closest('[inert],[aria-hidden=true],[aria-disabled=true],#sendAgain') &&
            !el.hasAttribute('formaction') &&
            (!el.form || new URL(el.form.action,location.href).origin===location.origin) &&
            (el.id === 'sendOtp' || !/שלח|send/i.test(words)) &&
            !/שוב|מחדש|שליח|שלחו|אחר|חזרה|החלפ|ביטול|resend|cancel|change|back|new.code/i.test(words)
    }"""):
        raise PortalError("ambiguous_verification_button")
    if not await candidate.is_enabled():
        return None
    return candidate


async def login_issue(page):
    """Only fixed error names may leave the browser service."""
    text = " ".join((await page.locator("body").inner_text(timeout=1800)).split())
    for pattern, reason in (
        (r"נחסמ|יותר מדי ניסיונות|מיצית את מספר|חרגת ממספר", "sign_in_blocked"),
        (r"תוקף הקוד פג|פג תוקף הקוד|הקוד (?:כבר )?(?:פג|אינו בתוקף)", "code_expired"),
        (
            r"קוד.{0,30}(?:שגוי|אינו תקין|לא נכון|לא תקין|לא תואם)|קוד לא זוהה|לא הקוד ששלחנו",
            "code_rejected",
        ),
        (r"אירעה (?:תקלה|שגיאה)|משהו השתבש|תקלה טכנית", "sign_in_error"),
    ):
        if re.search(pattern, text):
            return reason
    return None
