"""Session owned by a single person. Never serialize the browser state."""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from playwright.async_api import Error, Page, async_playwright

from . import actions, archive, collector, online, records, signin, vault
from .labs import search_labs

# Local inactivity budget only. No request is ever made to keep a portal session alive.
IDLE_SECONDS = 10 * 60
DOCUMENT_SECONDS = 180
HOME = "https://online.maccabi4u.co.il/"
AUTH = "mac.maccabi4u.co.il"
PORTAL = "online.maccabi4u.co.il"
SECTIONS = {
    "appointments": (("זימון וביטול תורים", "זימון תורים"), ("תורים עתידיים", "התורים שלי")),
    "schedule": (("זימון וביטול תורים", "זימון תורים"), ("זימון תור חדש",)),
    "message": (
        ("בקשות והודעות מרופאים/ות ומהמשרד",),
        ("בקשות מהמשרד או מהרופא/ה", "שליחת בקשה חדשה"),
    ),
    "doctor_requests": (
        ("בקשות והודעות מרופאים/ות ומהמשרד",),
        ("כל הבקשות וההודעות מהרופאים/ות", "בקשות והודעות מרופאים"),
    ),
    "labs": (("תיק רפואי", "התיק הרפואי שלי"), ("תוצאות בדיקות", "תוצאות בדיקות מעבדה")),
    "referrals": (("תיק רפואי",), ("הפניות", "הפניות לבדיקות וטיפולים")),
    "prescriptions": (("תרופות ומרשמים",), ("מרשמים בתוקף", "מרשמים", "המרשמים שלי")),
    "medications": (("תרופות ומרשמים",), ("תרופות שרכשתי", "רכישת תרופות בעבר", "תרופות קבועות")),
    "vaccines": (("תיק רפואי",), ("חיסונים", "פנקס חיסונים")),
    "visits": (("תיק רפואי",), ("סיכומי ביקור", "סיכומי ביקורים", "ביקורים אצל רופאים")),
    "certificates": (("תיק רפואי",), ("אישורים רפואיים", "אישורים ומסמכים")),
    "commitments": (("החזרים, אישורים והתחייבויות",), ("התחייבויות", "כל הבקשות")),
    "reimbursements": (("החזרים, אישורים והתחייבויות",), ("החזרים כספיים", "ההחזרים שלי")),
    "imaging": (("תיק רפואי",), ("תוצאות בדיקות דימות", "בדיקות דימות")),
    "allergies": (("תיק רפואי",), ("רגישויות", "אלרגיות ורגישויות")),
}


class PortalError(Exception):
    pass


def on_host(page: Page, host: str) -> bool:
    uri = urlsplit(page.url)
    return uri.scheme == "https" and uri.netloc == host


async def require_login_page(page):
    if not on_host(page, AUTH) or urlsplit(page.url).path.rstrip("/") != "/login":
        raise PortalError("unexpected_auth_screen")


async def visible(page, labels):
    """Select one navigation control across all aliases. Ignore matching page text."""
    pattern = re.compile(r"^\s*(?:" + "|".join(map(re.escape, labels)) + r")\s*$")
    controls = page.locator(
        "a[href], button, [role=button], [role=link], [role=tab], [role=menuitem]"
    ).filter(has_text=pattern, visible=True)
    count = await controls.count()
    if not count:
        return None
    if count != 1 or not await controls.evaluate("""el => {
      if (!el.checkVisibility({visibilityProperty:true, opacityProperty:true}) ||
          el.closest('[aria-hidden=true], [aria-disabled=true], [inert], :disabled')) return false;
      return [el.href, el.formAction, el.form?.action].filter(Boolean).every(
        url => new URL(url, location.href).origin === location.origin);
    }"""):
        raise PortalError("unsafe_or_ambiguous_control")
    return controls


async def settle(page):
    await page.wait_for_load_state("domcontentloaded")
    with suppress(Error):
        await page.wait_for_load_state("networkidle", timeout=2200)


async def active_profile(page):
    """Only read a selected member control. Never infer identity from other records."""
    if not on_host(page, PORTAL):
        return None
    labels = await page.evaluate(r"""() => {
      // Deduplicate observations of the same control, never distinct members
      // with the same display text. Refuse ambiguous choices even when hidden.
      const labels = new Map();
      const clean = value => (value || '').trim()
          .replace(/^הצג\s+פרטים\s+של(?:[:\s]+|$)/, '').trim();
      const comparable = value => clean(value).normalize('NFKC')
          .replace(/[\u200b-\u200f\u202a-\u202e\u2066-\u2069]/g, '').replace(/\s+/g,' ');
      const add = (el, value) => {
        const text = clean(value);
        if (text && text.length <= 80 && !text.includes('\n')) labels.set(el, text);
      };
      const selector = 'select,button,a,[role=button],[role=combobox],[aria-haspopup],[aria-expanded]';
      for (const el of document.querySelectorAll(selector)) {
        if (!el.checkVisibility({visibilityProperty:true, opacityProperty:true}) ||
            el.closest('[aria-hidden=true],[inert]')) continue;
        const hint = [el.ariaLabel, el.title, el.innerText, el.previousElementSibling?.innerText,
                      ...[...(el.labels || [])].map(e => e.innerText)];
        if (!hint.some(t => /^הצג\s+פרטים\s+של(?:[:\s]|$)/.test(t?.trim()))) continue;
        if (el.matches('select')) {
          if (el.multiple || el.selectedOptions.length !== 1) return [];
          const selected = comparable(el.selectedOptions[0].text);
          if (!selected || [...el.options].filter(o => comparable(o.text) === selected).length !== 1)
            return [];
        }
        add(el, el.selectedOptions?.[0]?.text || el.innerText || el.ariaLabel);
      }
      for (const label of document.querySelectorAll('label,span,div,p')) {
        if (!label.checkVisibility({visibilityProperty:true, opacityProperty:true}) ||
            label.closest('[aria-hidden=true],[inert]') ||
            !/^הצג פרטים של:?$/.test(label.innerText?.trim())) continue;
        const el = label.nextElementSibling;
        if (el?.checkVisibility({visibilityProperty:true, opacityProperty:true}) &&
            !el.closest('[aria-hidden=true],[inert]') && !el.querySelector('option,ul')) {
          add(el, el.innerText);
        }
      }
      return [...labels.values()];
    }""")
    return labels[0] if len(labels) == 1 else None


_LAB_HEADINGS = ("תוצאות אחרונות לפי בדיקה", "תוצאות מעבדה אחרונות", "בדיקות מעבדה")

# Verify the target section and collect its rendered rows in the same browser step.
# A delayed redirect, a menu label or a dashboard tile cannot identify a section.
_SECTION = r"""
({labels, otherSections, labs}) => {
  const main = 'main,[role=main],#mainContent,#MainContent';
  const region = 'section,[role=tabpanel],[role=region]';
  const heading = 'h1,h2,h3,h4,h5,h6,[role=heading]';
  const omit = 'nav,aside,footer,[role=navigation],[aria-hidden=true],[hidden],[inert],' +
               'script,style,template,input,textarea,select,button';
  const shown = el => el.checkVisibility({visibilityProperty:true, opacityProperty:true}) &&
                       !el.closest(omit);
  const text = el => {
    if (el.nodeType === Node.TEXT_NODE) return el.data;
    if (el.nodeType !== Node.ELEMENT_NODE || !shown(el)) return '';
    return [...el.childNodes].map(text).join(' ').replace(/\s+/g, ' ').trim();
  };
  const roots = new Set();
  for (const el of document.querySelectorAll(heading + ',' + region + ',' + main)) {
    if (!shown(el) || !el.closest(main)) continue;
    if (el.matches(heading)) {
      if (labels.includes(text(el))) roots.add(el.closest(region + ',' + main));
    } else if (labels.includes(el.ariaLabel?.trim())) roots.add(el);
  }
  const scopes = [...roots].filter(el => ![...roots].some(other =>
      other !== el && el.contains(other)));
  if (scopes.length !== 1) return null;
  const [root] = scopes;
  if (root.closest('[aria-busy=true]')) return null;
  const titles = [...root.querySelectorAll(heading)]
    .filter(el => shown(el) && el.closest(region + ',' + main) === root);
  if (titles.length && !labels.includes(text(titles[0]))) return null;
  if (titles.slice(1).some(el => (el.tagName === titles[0].tagName ||
          otherSections.includes(text(el))) && !labels.includes(text(el)))) return null;
  // Disallow another visible panel within this section. Prefer an explicit
  // unsupported layout over returning a different section's medical data.
  const inScope = el => {
    if (!shown(el) || el.closest('header,[aria-busy=true]')) return false;
    for (let p = el.parentElement; p && p !== root; p = p.parentElement) {
      if (p.matches(region) && (p.ariaLabel || p.querySelector(heading))) return false;
    }
    return true;
  };
  if (!labs) {
    const rows = 'tr,[role=row],dl,article,[role=listitem]';
    return [...root.querySelectorAll(rows)].filter(el =>
      inScope(el) && !el.querySelector(rows) &&
      (!el.matches('tr,[role=row]') || el.querySelector('td,[role=cell],[role=gridcell]'))
    ).slice(0,500).map(text).filter(Boolean);
  }
  // Rebuild a minimal table. Never send the full DOM, links, input values or
  // hidden rows to the parser. Preserve only the labels needed for association.
  const inert = document.implementation.createHTMLDocument();
  const clean = el => {
    const copy = inert.createElement(el.localName);
    for (const key of ['role','data-title','data-label']) {
      if (el.hasAttribute(key)) copy.setAttribute(key, el.getAttribute(key));
    }
    if (el.matches('td,th,dt,dd,caption,[role=cell],[role=gridcell],[role=rowheader],' +
                   '[role=columnheader]')) {
      copy.textContent = text(el);
    } else {
      for (const child of el.children) if (shown(child)) copy.append(clean(child));
    }
    return copy;
  };
  const tables = 'table,[role=table],[role=grid],dl';
  return [...root.querySelectorAll(tables)].filter(el => inScope(el) && !el.querySelector(tables))
    .map(el => {
      const table = clean(el);
      const prev = el.previousElementSibling;
      if (prev?.matches(heading + ',header') && shown(prev) && !table.querySelector('caption')) {
        const caption = inert.createElement('caption');
        caption.textContent = text(prev);
        table.prepend(caption);
      }
      return table.outerHTML;
    });
}
"""


async def _section_data(page, section: str) -> list[str]:
    if not on_host(page, PORTAL) or section not in SECTIONS:
        raise PortalError("section_unverified")
    labels = SECTIONS[section][1]
    if section == "labs":
        labels += _LAB_HEADINGS
    elif section == "commitments":
        # "All requests" is a navigation destination, not a commitments-only screen.
        labels = ("התחייבויות",)
    data = await page.evaluate(
        _SECTION,
        {
            "labels": labels,
            "otherSections": [label for _, names in SECTIONS.values() for label in names],
            "labs": section == "labs",
        },
    )
    if data is None or not on_host(page, PORTAL):
        raise PortalError("section_unverified")
    return data


async def read_rows(page, contains: str, limit: int, *, section: str) -> dict:
    if not 1 <= limit <= 30 or len(contains) > 100:
        raise PortalError("invalid_filter")
    data = await _section_data(page, section)
    sanitized = (re.sub(r"(?<!\d)\d{8,}(?!\d)", "[redacted]", item)[:1200] for item in data)
    rows = [item for item in sanitized if contains.casefold() in item.casefold()]
    return {
        "status": "ok" if rows else "no_matching_visible_rows" if data else "unsupported_layout",
        "rows": rows[:limit],
        "truncated": len(rows) > limit,
        "scope": "Visible rows on one screen only. Empty results do not imply an empty record.",
    }


@dataclass(repr=False)
class DocumentAccess:
    metadata: dict
    owner: tuple[dict, str]
    deadline: float
    review_id: str | None
    offset: int = 0


class Portal:
    def __init__(self):
        self.playwright = self.browser = self.page = None
        self.pending = None
        self.document: DocumentAccess | None = None
        self.last = None
        self.deadline = 0
        self.profile = self.binding = self.account = None
        self.active = False
        self.dashboard = False
        self.otp_submitted = False

    async def close(self):
        self.document = None
        self.active = False
        self.dashboard = False
        self.otp_submitted = False
        self.account = None
        self.profile = self.binding = self.pending = self.last = self.page = None
        self.deadline = 0
        if self.browser:
            with suppress(Error):
                await self.browser.close()
            self.browser = None
        if self.playwright:
            with suppress(Error):
                await self.playwright.stop()
            self.playwright = None

    async def expire(self):
        if self.document and monotonic() >= self.document.deadline:
            self.document = None
        if ((self.playwright or self.active or self.page) and monotonic() >= self.deadline) or (
            self.page and self.page.is_closed()
        ):
            await self.close()
        elif self.pending and monotonic() >= self.pending[2]:
            self.last = (self.pending[0], {"status": "expired"})
            self.pending = None

    async def login(self, ident: str, method: str):
        if not re.fullmatch("[0-9]{9}", ident) or method not in {"push", "sms", "browser"}:
            return {"status": "invalid_login_input"}
        await self.close()
        self.account = records.account_binding(ident)
        self.playwright = await async_playwright().start()
        channel = os.getenv("MACCABI_BROWSER_CHANNEL") or (
            "chrome"
            if sys.platform == "darwin" and Path("/Applications/Google Chrome.app").exists()
            else None
        )
        self.browser = await self.playwright.chromium.launch(
            channel=channel,
            headless=method != "browser",
            chromium_sandbox=True,
            env={
                key: value
                for key, value in os.environ.items()
                if not key.startswith(("OP_", "MACCABI_OP_", "MACCABI_ARCHIVE_"))
                and key != "CREDENTIALS_DIRECTORY"
            },
        )
        context = await self.browser.new_context(
            locale="he-IL",
            timezone_id="Asia/Jerusalem",
            accept_downloads=False,
            service_workers="block",
        )
        page = self.page = await context.new_page()
        page.set_default_timeout(10000)
        self.deadline = monotonic() + 180
        response = await page.goto(HOME, wait_until="domcontentloaded", timeout=45000)
        if response and response.status == 403:
            raise PortalError("portal_access_denied")
        field = page.get_by_role("textbox", name="מספר תעודת זהות")
        await field.wait_for(timeout=30000)
        await require_login_page(page)
        await field.fill(ident)
        await require_login_page(page)
        await page.get_by_role("button", name="המשך", exact=True).click()
        if method == "browser":
            return {"status": "finish_in_browser"}
        label = r"כניסה מהירה ומאובטחת" if method == "push" else r"קוד.{0,25}SMS"
        button = page.get_by_role("button", name=re.compile(label, re.IGNORECASE))
        await button.wait_for(timeout=18000)
        await require_login_page(page)
        await button.click()
        return await signin.challenge(page, method)

    async def otp(self, code: str):
        if (
            not self.page
            or self.active
            or self.otp_submitted
            or not re.fullmatch("[0-9]{4,8}", code)
        ):
            raise PortalError("invalid_otp_state")
        page = self.page
        await require_login_page(page)
        fields = await signin.code_fields(page)
        if fields is None:
            raise PortalError("unsupported_otp_layout")
        await require_login_page(page)
        count = await fields.count()
        if count == 1 and await fields.get_attribute("id") == "otp-input" and len(code) != 6:
            raise PortalError("invalid_otp_state")
        # Some layouts auto-submit on the last digit. A second owner request
        # must never type again, even if the response was lost or delayed.
        self.otp_submitted = True
        if count == 1:
            await fields.fill("")
            await fields.press_sequentially(code, delay=55)
        elif count == len(code) and await fields.first.get_attribute("maxlength") == "1":
            for i, digit in enumerate(code):
                await require_login_page(page)
                await fields.nth(i).press(digit)
        else:
            raise PortalError("unsupported_otp_layout")
        await asyncio.sleep(1)
        if on_host(page, AUTH) and await signin.code_fields(page):
            await require_login_page(page)
            problem = await signin.login_issue(page)
            if problem:
                await self.close()
                return {"status": problem}
            button = await signin.verify_button(page, fields)
            if button:
                if not await fields.evaluate_all(
                    "(els, expected) => els.map(el => el.value).join('') === expected", code
                ):
                    raise PortalError("incomplete_code_entry")
                await require_login_page(page)
                await button.click()
                return {"status": "verifying", "step": "verification_button"}
        return {"status": "verifying"}

    async def verify(self):
        if self.dashboard:
            return bool(
                self.page
                and self.profile
                and await online.verified_member(self.page, self.account) == self.profile
            )
        return bool(self.page and self.profile and await active_profile(self.page) == self.profile)

    def session_info(self) -> dict:
        if self.active:
            return {
                "status": "connected",
                "pending": bool(self.pending),
                "local_idle_seconds_remaining": max(0, int(self.deadline - monotonic())),
                "instruction": "Reuse this session. Maccabi may sign out sooner.",
            }
        if self.binding:
            return {
                "status": "profile_review_required",
                "pending": False,
                "instruction": "Owner must check the profile in the private terminal.",
            }
        if self.page:
            return {
                "status": "login_in_progress",
                "pending": False,
                "instruction": "Wait for the owner. Do not start another login.",
            }
        ready = vault.configured()
        return {
            "status": "login_required",
            "pending": False,
            "vault_configured": ready,
            "instruction": (
                "Ask the owner to run maccabi-mcp login --method push in a private terminal. "
                + (
                    "The service retrieves the identifier from its 1Password vault. "
                    if ready
                    else "For headless identification, configure a dedicated read-only 1Password vault on the host. "
                )
                + "Never ask for or store an ID, code, password, cookie or token in chat."
            ),
        }

    async def wait_for_profile(self):
        if not self.page or self.active:
            return {"status": "no_login_pending"}
        if self.binding:
            return {"status": "profile_review_required"}
        # A redirect can return to the portal before the profile selector renders.
        # Never reload the login screen or resend a challenge. The dashboard
        # displays a greeting only. Its read-only lab tab has the member ID.
        stop = min(monotonic() + 90, self.deadline)
        saw_portal = False
        tried_dashboard = False
        auth_error = None
        next_check = 0.0
        while monotonic() < stop and not self.page.is_closed():
            if on_host(self.page, PORTAL):
                saw_portal = True
                with suppress(Error):
                    if (
                        self.account
                        and not tried_dashboard
                        and await online.has_dashboard(self.page)
                    ):
                        tried_dashboard = True
                        self.dashboard = True
                        try:
                            self.profile = await online.open_latest(self.page, self.account)
                        except (Error, PortalError):
                            self.profile = None
                        if not self.profile:
                            break
                    elif not tried_dashboard:
                        self.profile = await active_profile(self.page)
                if self.profile and monotonic() < stop:
                    self.binding = secrets.token_hex(16)
                    self.deadline = monotonic() + 120
                    return {"status": "profile_review_required"}
            elif on_host(self.page, AUTH) and monotonic() > next_check:
                next_check = monotonic() + 2
                with suppress(Error):
                    auth_error = await signin.login_issue(self.page)
                    if auth_error:
                        break
            await asyncio.sleep(0.5)
        status = "profile_not_recognized" if saw_portal else "login_timed_out"
        if not saw_portal and on_host(self.page, AUTH):
            with suppress(Error):
                if await signin.code_fields(self.page):
                    status = "still_on_code_screen"
        await self.close()
        return {"status": auth_error or status}

    async def start_login(self, ident: str | None, method: str):
        # Called under the service lock. A second CLI may have completed login
        # between the CLI preflight and this request.
        if self.active or self.page:
            return self.session_info()
        if ident is None:
            try:
                ident = await vault.read_identifier()
            except vault.VaultUnavailable:
                return {
                    "status": "vault_unavailable",
                    "instruction": "Check the service credential and dedicated 1Password login item.",
                }
        try:
            return await self.login(ident, method)
        except (Error, PortalError, asyncio.CancelledError):
            await self.close()
            raise

    async def screen(self, section):
        if section not in SECTIONS:
            raise PortalError("unsupported_section")
        page = self.page
        await page.goto(HOME, wait_until="domcontentloaded", timeout=30000)
        await settle(page)
        if not await self.verify():
            await self.close()
            raise PortalError("login_or_profile_check_required")
        group, labels = SECTIONS[section]
        target = await visible(page, labels)
        if not target:
            menu = await visible(page, group)
            if menu:
                await menu.click()
                await settle(page)
                if not await self.verify():
                    raise PortalError("profile_unverified")
                target = await visible(page, labels)
        if not target or not on_host(page, PORTAL):
            raise PortalError("section_unavailable")
        await target.click()
        await settle(page)
        if not await self.verify():
            raise PortalError("profile_unverified")
        return page

    async def private(self, op, params):
        if self.dashboard:
            if op == "labs" and not params.keys() - {
                "query",
                "date_from",
                "date_to",
                "limit",
                "include_values",
            }:
                result = await online.collect(self, "labs")
                return {**search_labs(pages=result["rows"], **params), "limited": True}
            if op == "record" and (
                params.get("section") in online.SUPPORTED_CARDS
                or params.get("section") == "imaging"
            ):
                limit = params["limit"]
                contains = params["contains"]
                if not 1 <= limit <= 30 or len(contains) > 100:
                    raise PortalError("invalid_filter")
                result = await online.collect(self, params["section"])
                if result.get("observed_empty") == params["section"]:
                    return {
                        "status": "unverified"
                        if params["section"] == "appointments"
                        else "no_matching_visible_rows",
                        "empty_scope": records.EMPTY_SCOPES[params["section"]],
                        "rows": [],
                        "limited": True,
                    }
                rows = [r for r in result["rows"] if contains.casefold() in r.casefold()]
                return {
                    "status": "ok" if rows else "no_matching_visible_rows",
                    "rows": rows[:limit],
                    "truncated": True,
                    "limited": True,
                }
            raise PortalError("section_unavailable")
        if op == "record":
            section = params["section"]
            if section in {"labs", "schedule", "message"}:
                raise PortalError("unsupported_section")
            page = await self.screen(section)
            data = await read_rows(page, params["contains"], params["limit"], section=section)
            if not await self.verify():
                raise PortalError("profile_unverified")
            return data
        if op == "labs":
            allowed = {"query", "date_from", "date_to", "limit", "include_values"}
            if params.keys() - allowed:
                raise PortalError("invalid_filter")
            page = await self.screen("labs")
            latest = await visible(page, _LAB_HEADINGS[:1])
            if latest:
                await latest.click()
                await settle(page)
                if not await self.verify():
                    raise PortalError("profile_unverified")
            tables = await _section_data(page, "labs")
            if not await self.verify():
                raise PortalError("profile_unverified")
            return search_labs(pages=tables, **params)
        section, func = {
            "appointments": ("appointments", actions.list_appointments),
            "cancel": ("appointments", actions.prepare_cancellation),
            "slots": ("schedule", actions.list_slots),
            "book": ("schedule", actions.prepare_booking),
            "message": ("message", actions.prepare_message),
        }[op]
        page = await self.screen(section)
        result = await func(page, **params)
        if not await self.verify():
            raise PortalError("profile_unverified")
        if isinstance(result, actions.PreparedAction):
            review_id = secrets.token_hex(10)
            self.pending = (review_id, result, monotonic() + 180)
            return {
                "status": "pending_owner_review",
                "review_id": review_id,
                "action": result.preview["action"],
                "expires_within_seconds": 180,
                "instruction": "Ask the owner to review in their own terminal. No action confirmed.",
            }
        return result

    async def sync(self, section):
        """Commit one section only after rechecking the same account and page."""
        if section not in collector.SECTIONS:
            return {"status": "unsupported_section"}
        if not archive.configured():
            return {"status": "archive_disabled"}
        data = records.check_profile(self.account, self.profile)
        try:
            async with asyncio.timeout(110):
                reader = online if self.dashboard else collector
                result = await reader.collect(self, section)
                if not self.active or not await self.verify() or monotonic() >= self.deadline:
                    raise PortalError("profile_unverified")
        except PortalError as exc:
            if str(exc) in {"profile_unverified", "login_or_profile_check_required"}:
                await self.close()
                return records.note_failure(data, section, "login_required")
            return records.note_failure(data, section, "unreadable")
        except (TimeoutError, Error, actions.ActionError):
            return records.note_failure(data, section, "read_failed")
        outcome = records.store(data, section, result)
        if outcome["status"] in {"ok", "limited"}:
            self.deadline = monotonic() + IDLE_SECONDS
        return outcome

    def _document(self, op, params):
        """One owner-reviewed read, serialized by the service lock, including offline."""
        from . import documents

        key = params.get("document_id")
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
            return {"status": "invalid_input"}
        extra = params.keys() - {"document_id"}
        if (
            (op == "document_review" and extra)
            or (op == "approve_document" and extra != {"review_id"})
            or (op == "read_document_chunk" and extra - {"offset", "size"})
        ):
            return {"status": "invalid_input"}
        if not archive.configured():
            return {"status": "archive_disabled"}
        # Validate the current authenticated index even across continuation reads.
        # Do not open the PDF until the operator has approved this exact entry.
        snapshot = records._read()
        index = snapshot.get("documents", {}) if snapshot else {}
        if not isinstance(index, dict):
            self.document = None
            raise archive.ArchiveError
        item = index.get(key)
        if item is None:
            if self.document and self.document.metadata["document_id"] == key:
                self.document = None
            return {"status": "document_not_found"}
        owner = (snapshot["account"], snapshot["profile"])
        if not all(owner):
            self.document = None
            raise archive.ArchiveError
        if self.document and self.document.owner != owner:
            self.document = None
        metadata = documents._metadata(key, item)
        if (
            self.document
            and self.document.metadata["document_id"] == key
            and self.document.metadata != metadata
        ):
            self.document = None
        if op == "document_review":
            review_id = secrets.token_hex(16)
            self.document = DocumentAccess(
                metadata, owner, monotonic() + DOCUMENT_SECONDS, review_id
            )
            return {"status": "review", "review_id": review_id, **metadata}
        access = self.document
        current = access and access.metadata == metadata and monotonic() < access.deadline
        if op == "approve_document":
            review_id = params["review_id"]
            if not (
                current
                and access.review_id
                and isinstance(review_id, str)
                and re.fullmatch("[0-9a-f]{32}", review_id)
                and secrets.compare_digest(access.review_id, review_id)
            ):
                return {"status": "review_changed"}
            self.document = DocumentAccess(metadata, owner, monotonic() + DOCUMENT_SECONDS, None)
            return {"status": "approved", "expires_within_seconds": DOCUMENT_SECONDS}
        if not current or access.review_id is not None:
            return {
                "status": "document_approval_required",
                "instruction": "Ask the owner to review this ID in their private console. "
                "Never run the approval command yourself.",
            }
        if params.get("offset", 0) != access.offset:
            return {"status": "invalid_offset"}
        # Clear first so errors, expiry during decryption and the final chunk revoke access.
        self.document = None
        result = documents.read_document_chunk(**params)
        if monotonic() >= access.deadline:
            return {"status": "document_approval_required"}
        if result.get("next_offset") is not None:
            access.offset = result["next_offset"]
            self.document = access
        return result

    async def dispatch(self, op, params):
        await self.expire()
        try:
            if op == "archive_status":
                return records.status()
            if op in {"remember_medical_context", "recall_medical_context"}:
                from . import medical_memory

                if op == "remember_medical_context" and params.keys() == {"topic", "summary"}:
                    return medical_memory.remember_medical_context(**params)
                if op == "recall_medical_context" and not params.keys() - {"topic"}:
                    return medical_memory.recall_medical_context(**params)
                return {"status": "invalid_input"}
            if op == "review_referrals":
                from . import referrals

                if params.keys() - {"offset", "limit", "as_of"}:
                    return {"status": "invalid_input"}
                return await asyncio.to_thread(referrals.review_referrals, **params)
            if op in {"document_review", "approve_document", "read_document_chunk"}:
                return self._document(op, params)
            if op == "list_documents":
                from . import documents

                if not params.keys() - {"section", "offset", "limit"}:
                    return documents.list_documents(**params)
                return {"status": "invalid_input"}
            if op in {"labs", "record", "appointments"}:
                params = params.copy()
                source = params.pop("source", "auto")
                if source == "archive" or (source == "auto" and archive.configured()):
                    return records.query(op, params)
                if source not in {"portal", "auto"}:
                    return {"status": "invalid_input"}
                if op == "record" and (params.pop("offset", 0) or params.pop("history", False)):
                    return {"status": "archive_only_option"}
            if op == "logout":
                if self.dashboard and self.page:
                    with suppress(Error, PortalError):
                        await online.logout(self.page)
                await self.close()
                return {"status": "closed"}
            if op == "vault_check":
                try:
                    await vault.read_identifier()
                except vault.VaultUnavailable:
                    return {"status": "vault_unavailable"}
                return {"status": "vault_ready"}
            if self.active and (not await self.verify() or monotonic() >= self.deadline):
                await self.close()
            if op == "login":
                return await self.start_login(**params)
            if op == "otp":
                return await self.otp(**params)
            if op == "wait":
                return await self.wait_for_profile()
            if op in {"profile", "bind"}:
                if not self.binding or self.active or not await self.verify():
                    return {"status": "profile_not_available"}
                if op == "profile":
                    return {
                        "status": "profile",
                        "profile": self.profile,
                        "binding": self.binding,
                        "archive_enabled": archive.configured(),
                    }
                if not secrets.compare_digest(self.binding, params["binding"]):
                    return {"status": "profile_changed"}
                if archive.configured():
                    records.check_profile(self.account, self.profile)
                self.binding = None
                self.active = True
                self.deadline = monotonic() + IDLE_SECONDS
                return self.session_info()
            if op == "status":
                return self.session_info()
            if op == "outcome":
                if self.pending and params.get("review_id") == self.pending[0]:
                    return {"status": "pending_owner_review"}
                if self.last and params.get("review_id") == self.last[0]:
                    return self.last[1]
                return {"status": "unknown"}
            if not self.active:
                return self.session_info()
            if op in {"discard", "review", "approve"}:
                if not self.pending:
                    return {"status": "no_pending_review"}
                key, item, _ = self.pending
                if op == "review":
                    return {
                        "status": "review",
                        "review_id": key,
                        "profile": self.profile,
                        "preview": item.preview,
                    }
                if not secrets.compare_digest(params["review_id"], key):
                    return {"status": "review_changed"}
                self.pending = None
                self.last = (key, {"status": "unknown"})
                self.last = (
                    key,
                    await item.commit() if op == "approve" else {"status": "discarded"},
                )
                return self.last[1]
            if self.pending:
                return {"status": "review_in_progress"}
            if op in {"save_lab_report", "save_attachment"}:
                from . import attachments, imaging, reports, visits

                if op == "save_lab_report" and not params:
                    report = await reports.save_lab_report(self)
                elif op == "save_attachment" and params.keys() == {"section", "index"}:
                    if params["section"] == "imaging":
                        report = await imaging.save_attachment(self, params["index"])
                    elif params["section"] == "visits":
                        report = await visits.save_attachment(self, params["index"])
                    else:
                        report = await attachments.save_attachment(self, **params)
                else:
                    return {"status": "invalid_input"}
                if report["status"] in {"archive_owner_mismatch", "profile_unverified"}:
                    await self.close()
                elif report["status"] == "ok":
                    self.deadline = monotonic() + IDLE_SECONDS
                return report
            if op == "history_step":
                from . import history

                if not archive.configured():
                    return {"status": "archive_disabled"}
                if params.keys() != {"index"}:
                    return {"status": "invalid_input"}
                return await history.history_step(self, params["index"])
            if op == "sync":
                return await self.sync(params.get("section"))
            if op == "clinic_slots":
                from . import availability

                if params.keys() != {"doctor_key", "doctor"}:
                    return {"status": "invalid_input"}
                result = await availability.clinic_slots(self, **params)
                if result.get("status") == "profile_unverified":
                    await self.close()
            else:
                result = await self.private(op, params)
            # The expiry task shares our lock. Never return data from a request
            # that ran past the deadline, even if the tab still looks signed in.
            if monotonic() >= self.deadline:
                await self.close()
                return self.session_info()
            if result.get("status") in {
                None,
                "ok",
                "no_match",
                "no_matching_visible_rows",
                "pending_owner_review",
            }:
                self.deadline = monotonic() + IDLE_SECONDS
            return result
        except records.OwnerMismatch:
            await self.close()
            return {"status": "archive_owner_mismatch"}
        except archive.ArchiveError:
            return {
                "status": "archive_unavailable",
                "instruction": "Check storage and original key. Do not reset either.",
            }
        except PortalError as e:
            if str(e) in {"profile_unverified", "login_or_profile_check_required"}:
                await self.close()
                return self.session_info()
            return {"status": str(e)}
        except actions.ActionError as e:
            return {"status": "action_not_confirmed", "reason": str(e)}
        except ValueError:
            return {"status": "invalid_input"}
        except Error:
            if self.active:
                await self.close()
            return {"status": "portal_unavailable", "instruction": "Check the portal manually."}
