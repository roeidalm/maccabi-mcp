"""Collect visible records for one approved profile, without retaining browser state."""

from __future__ import annotations

import re
from html import escape

from playwright.async_api import Page
from playwright.async_api import TimeoutError as BrowserTimeout

from . import actions, labs
from . import portal as site

SECTIONS = (
    "labs",
    "appointments",
    "doctor_requests",
    "referrals",
    "prescriptions",
    "medications",
    "vaccines",
    "visits",
    "certificates",
    "commitments",
    "reimbursements",
    "imaging",
    "allergies",
)
_MAX_BYTES = 2 * 1024 * 1024
_MAX_PAGES = 20
_LAB_FIELDS = ("name", "date", "value", "unit", "reference_range")


async def _verify(portal: site.Portal, page: Page) -> None:
    if (
        not portal.active
        or not page
        or portal.page is not page
        or not await portal.verify()
        or site.monotonic() >= portal.deadline
    ):
        raise site.PortalError("profile_unverified")


def _lab_rows(tables: list[str]) -> tuple[list[str], bool, int]:
    """One inert card per dated result. Omit unrecognized cells and all DOM attributes."""
    rows = []
    partial = False
    skipped_rows = 0
    for table in tables:
        records, skipped = labs.normalized_results([table])
        skipped_rows += skipped
        if skipped or not records:
            partial = True
        for fields in records:
            card = "".join(
                f"<dt>{key}</dt><dd>{escape(fields[key])}</dd>"
                for key in _LAB_FIELDS
                if fields.get(key)
            )
            rows.append(f"<dl>{card}</dl>")
    return rows, partial, skipped_rows


def _redact(text: str) -> str:
    # Match the online reader's ID masking without removing dates or lab ranges.
    text = re.sub(r"(?<!\d)\d{8,}(?!\d)", "[redacted]", text)
    text = re.sub(r"[^\s@|:]+@[^\s@|:]+", "[redacted]", text)
    return re.sub(r"https?://\S+", "[redacted]", text, flags=re.IGNORECASE)


async def _read(page: Page, section: str) -> tuple[list[str], bool, int]:
    data = await site._section_data(page, section)
    if sum(len(item.encode()) for item in data) > _MAX_BYTES:
        raise site.PortalError("section_too_large")
    if section == "labs":
        return _lab_rows(data)
    # Limit of the scoped visible-row extractor.
    return [_redact(item) for item in data], len(data) >= 500, 0


async def _appointments(page: Page, rows: list[str]) -> tuple[list[dict], bool]:
    """Keep only structured appointments also present in the verified section."""
    try:
        result = await actions.list_appointments(page)
    except (actions.ActionError, BrowserTimeout):
        return [], True
    slots = {(item["date"], item["time"]) for item in result["appointments"]}
    found = []
    for row in rows:
        dates = actions._DATE.findall(row)
        times = actions._TIME.findall(row)
        if len(dates) != 1 or len(times) != 1 or not actions._PROVIDER.search(row):
            continue
        try:
            day, time = actions._date(dates[0]), actions._time(times[0])
        except actions.ActionError:
            continue
        if (day, time) in slots:
            found.append({"date": day, "time": time, "details": actions._redact_contacts(row)})
    return found, result["truncated"] or len(found) != len(rows)


# Distinguish a positive empty statement from an unsupported or loading screen.
# Only a section containing *just* its heading and a visible notice qualifies.
_EMPTY_APPOINTMENTS = r"""
labels => {
  const main = 'main,[role=main],#mainContent,#MainContent';
  const scope = main + ',section,[role=tabpanel],[role=region]';
  const headings = 'h1,h2,h3,h4,h5,h6,[role=heading]';
  const candidates = [...document.querySelectorAll(headings)].filter(h =>
      h.closest(main) && !h.closest('nav,aside,footer,header,[aria-hidden=true],[inert]') &&
      h.checkVisibility({visibilityProperty:true, opacityProperty:true}) &&
      labels.includes(h.innerText.trim()));
  if (candidates.length !== 1) return false;
  const [h] = candidates;
  const root = h.closest(scope);
  if (root.closest('[aria-busy=true]') ||
      root.querySelector('[aria-busy=true],[aria-hidden=true],[inert],nav,aside,footer,form,a,button,table') ||
      [...root.querySelectorAll('*')].some(el =>
          !el.checkVisibility({visibilityProperty:true, opacityProperty:true}))) return false;
  const prefix = h.innerText.trim() + ' ';
  const text = root.innerText.trim().replace(/\s+/g, ' ');
  return text.startsWith(prefix) &&
      /^(?:אין (?:לך )?|לא נמצאו )תורים עתידיים[.!]?$/.test(text.slice(prefix.length));
}
"""


# Never click a generic "next" control in a medical workflow. Follow only a
# same-path numeric page link in the verified section, without running its
# click handler. False means more data may exist but we cannot safely follow it.
_NEXT = r"""
labels => {
  const scope = 'main,[role=main],#mainContent,#MainContent,section,[role=tabpanel],[role=region]';
  const heading = 'h1,h2,h3,h4,h5,h6,[role=heading]';
  const shown = el => el.checkVisibility({visibilityProperty:true, opacityProperty:true}) &&
      !el.closest('[hidden],[inert],[aria-hidden=true],[aria-busy=true],aside,footer,header');
  const candidates = [];
  for (const el of document.querySelectorAll('a,button,[role=link],[role=button]')) {
    if (!shown(el) || el.closest(':disabled,[aria-disabled=true]')) continue;
    const root = el.closest(scope);
    if (!root || !root.closest('main,[role=main],#mainContent,#MainContent')) continue;
    const names = [el.innerText, el.ariaLabel, el.title].map(s => s?.trim() || '');
    const pager = el.closest('nav,[role=navigation],.pagination,.pager');
    if (!el.relList?.contains('next') &&
        !names.some(s => /^(?:ל?(?:ה?עמוד|ה?דף) הבא|Next page)$/i.test(s) ||
                       (pager && /^(?:הבא|Next)$/i.test(s)))) continue;
    if (!labels.includes(root.ariaLabel?.trim()) &&
        ![...root.querySelectorAll(heading)].some(h => h.closest(scope) === root &&
            shown(h) && labels.includes(h.innerText.trim()))) continue;
    candidates.push(el);
  }
  if (!candidates.length) return null;
  const [el] = candidates;
  if (candidates.length !== 1 || !el.matches('a[href]') ||
      el.closest('form,[download],[onclick]')) return false;
  const url = new URL(el.href, location.href);
  if (url.origin !== location.origin || url.pathname !== location.pathname ||
      url.username || url.password || url.hash) return false;
  const current = new URL(location.href);
  const entries = [...url.searchParams];
  if (entries.length !== 1) return false;
  const [[key, value]] = entries;
  if (!/^(page|p|pageIndex|pageNumber|pageNo)$/i.test(key) || !/^\d{1,5}$/.test(value))
    return false;
  if (current.search && (current.searchParams.size !== 1 || !current.searchParams.has(key)))
    return false;
  const previous = current.searchParams.get(key) ?? (/^pageIndex$/i.test(key) ? '0' : '1');
  return Number(previous) + 1 === Number(value) ? url.href : false;
}
"""


async def collect(portal: site.Portal, section: str) -> dict:
    """Read one section under the service lock. Reject empty or unverifiable screens."""
    if section not in SECTIONS:
        raise site.PortalError("unsupported_section")
    if portal.pending:
        raise site.PortalError("review_in_progress")
    await _verify(portal, portal.page)
    page = await portal.screen(section)
    labels = site.SECTIONS[section][1]
    if section == "labs":
        labels += site._LAB_HEADINGS
    elif section == "commitments":
        labels = ("התחייבויות",)
    rows: list[str] = []
    appointments: list[dict] = []
    seen = set()
    size = 0
    skipped_rows = 0
    truncated = False
    while True:
        await _verify(portal, page)
        items, partial, skipped = await _read(page, section)
        if (
            section == "appointments"
            and not seen
            and len(items) <= 1
            and await page.evaluate(_EMPTY_APPOINTMENTS, labels)
        ):
            await _verify(portal, page)
            return {"rows": [], "pages": 1, "truncated": False, "appointments": []}
        if not items and not seen and section == "labs":
            # A landing page may list panels rather than dated results.
            latest = await site.visible(page, site._LAB_HEADINGS[:1])
            if latest:
                await _verify(portal, page)
                await latest.click()
                await site.settle(page)
                await _verify(portal, page)
                items, _, extra = await _read(page, section)
                skipped += extra
                partial = True  # Latest-only view can omit older tests.
        await _verify(portal, page)
        if not items:
            raise site.PortalError("no_readable_rows")
        fingerprint = tuple(items)
        if fingerprint in seen:
            truncated = True
            break
        seen.add(fingerprint)
        skipped_rows += skipped
        truncated |= partial
        size += sum(len(item.encode()) for item in items)
        if size > _MAX_BYTES:
            raise site.PortalError("section_too_large")
        rows.extend(items)
        if section == "appointments":
            visits, partial = await _appointments(page, items)
            appointments.extend(visits)
            truncated |= partial
        target = await page.evaluate(_NEXT, labels)
        await _verify(portal, page)
        if target is None:
            break
        if not target or len(seen) >= _MAX_PAGES:
            truncated = True
            break
        response = await page.goto(target, wait_until="domcontentloaded", timeout=30000)
        await site.settle(page)
        await _verify(portal, page)
        if not response or response.status != 200 or page.url != target:
            raise site.PortalError("section_unverified")
    result = {"rows": rows, "pages": len(seen), "truncated": truncated}
    if section == "labs":
        result["skipped_rows"] = skipped_rows
    elif appointments:
        result["appointments"] = appointments
    return result
