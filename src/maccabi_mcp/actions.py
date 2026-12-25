"""Conservative Hebrew UI workflows. Callers must verify the patient first.

Only PreparedAction.commit may activate a final action. It belongs in the owner's
approval path, never directly in a tool callable by the model.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic
from urllib.parse import urlsplit

from playwright.async_api import ElementHandle, Error, Locator, Page

_ORIGINS = {"https://online.maccabi4u.co.il"}
_DATE = re.compile(r"(?<!\d)(\d{1,2}/\d{1,2}/(?:20)?\d{2})(?!\d)")
_TIME = re.compile(r"(?<!\d)([01]?\d:[0-5]\d|2[0-3]:[0-5]\d)(?!\d)")
_DAY = re.compile(r"תורים פנויים ליום[^0-9]{0,12}" + _DATE.pattern)
_TITLE = r"""(?:ד["״׳']?ר|פרופ[׳']?)"""
_PROVIDER = re.compile(r"(?<![א-ת])ל?" + _TITLE + r"\s+")
_VISITS = {
    "במרפאה": ("ביקור רגיל", "ביקור במרפאה", "תור במרפאה"),
    "טלפוני": ("ביקור טלפוני", "תור טלפוני"),
    "וידאו": ("ביקור וידאו", "ביקור וידיאו", "תור וידאו", "תור וידיאו"),
}
_SEND = "אישור ושליחת הבקשה"
_BOOK = "אישור וקביעת התור"
_CANCEL = ("ביטול תור", "ביטול התור")
_SUCCESS = {
    "book": r"התור (?:שלך |שלכם )?(?:נקבע|זומן) בהצלחה",
    "cancel": r"התור (?:שלך |שלכם )?בוטל בהצלחה",
    "message": r"הבקשה (?:שלך |שלכם )?(?:נשלחה|התקבלה) בהצלחה",
}
_TIMEOUT = 4500
_CONTROLS = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


class ActionError(RuntimeError):
    """Safe, non-identifying failure. Never include Playwright diagnostics."""


def _check(page: Page) -> None:
    url = urlsplit(page.url)
    if f"{url.scheme}://{url.netloc}" not in _ORIGINS:
        raise ActionError("Unexpected portal origin. Check the signed-in session.")


def _date(raw: str) -> str:
    try:
        if re.fullmatch(r"20\d\d-\d\d-\d\d", raw):
            return datetime.strptime(raw, "%Y-%m-%d").date().isoformat()
        if _DATE.fullmatch(raw):
            day, month, year = raw.split("/")
            return datetime(2000 + int(year) % 100, int(month), int(day)).date().isoformat()
    except ValueError:
        pass
    raise ActionError("Use a valid date in YYYY-MM-DD or DD/MM/YYYY format.")


def _time(raw: str) -> str:
    if not _TIME.fullmatch(raw):
        raise ActionError("Use local time in HH:MM format.")
    return raw.zfill(5)


def _name(doctor: str) -> re.Pattern:
    """Never let arbitrary caller text select an arbitrary clickable control."""
    raw = " ".join(doctor.split())
    prefix = re.match(_TITLE + r"\s+", raw)
    name = raw[prefix.end() :] if prefix else raw
    if (
        _CONTROLS.search(doctor)
        or "\n" in doctor
        or not re.fullmatch(r"""[א-תA-Za-z][א-תA-Za-z׳'״". -]{1,78}""", name)
    ):
        raise ActionError("Supply the physician's full displayed name.")
    title = prefix.group() if prefix else ""
    title_rx = r"פרופ[׳']?" if title.startswith("פרופ") else r"""ד["״׳']?ר"""
    if not title:
        title_rx = _TITLE
    return re.compile(title_rx + r"\s+" + r"\s+".join(map(re.escape, name.split())))


def _text(scope: Page | Locator, *labels: str) -> Locator:
    exact = re.compile(r"^\s*(?:" + "|".join(map(re.escape, labels)) + r")\s*$")
    return scope.get_by_text(exact).filter(visible=True)


async def _one(locator: Locator) -> Locator:
    try:
        await locator.first.wait_for(state="visible", timeout=_TIMEOUT)
    except Error:
        raise ActionError(
            "Required screen or control unavailable. Review in Maccabi Online."
        ) from None
    if await locator.count() != 1:
        raise ActionError("Multiple matches on screen. Refusing to choose between them.")
    return locator


async def _click(page: Page, locator: Locator) -> None:
    target = await _one(locator)
    _check(page)
    await target.click(timeout=_TIMEOUT)


async def _body(page: Page) -> str:
    _check(page)
    return await page.locator("body").inner_text(timeout=_TIMEOUT)


def _doctor_label(page: Page, doctor: str) -> Locator:
    return page.get_by_text(re.compile(r"^\s*" + _name(doctor).pattern + r"\s*$")).filter(
        visible=True
    )


def _matches_doctor(text: str, doctor: str) -> bool:
    # Require a whole name, not a prefix of a longer name on the review screen.
    return bool(
        re.search(
            r"(?:^|[\s:|])ל?" + _name(doctor).pattern + r"(?=\s*(?:$|[|,\n\t]))",
            text,
            re.MULTILINE,
        )
    )


# Bind a preview to a *specific node* and the displayed page. Never persist this
# state, pass it to MCP or put it in error messages. No screenshot or HTML dump.
_VIEW = """
button => {
  if (!button.isConnected || button.matches(':disabled, [aria-disabled=true]') ||
      !button.checkVisibility({visibilityProperty: true, opacityProperty: true}))
    return null;
  const destinations = [button.form?.action, button.formAction, button.href].filter(Boolean);
  if (destinations.some(url => new URL(url, location.href).origin !== location.origin))
    return null;
  const fields = Array.from(document.querySelectorAll('input, textarea, select'))
    .filter(el => el.type !== 'password' && (el.type === 'hidden' || el.checkVisibility()))
    .map(el => [el.type, el.id, el.name, el.value, el.checked]);
  return [location.href, document.body.innerText, fields, button.innerText,
          destinations, button.getAttribute("aria-label")];
}
"""


@dataclass(repr=False)
class PreparedAction:
    """One-use, in-memory capability. Owner approval is enforced by the caller."""

    preview: dict
    _page: Page
    _button: ElementHandle
    _state: list
    _kind: str
    _created: float = field(default_factory=monotonic)
    _used: bool = False

    async def commit(self) -> dict:
        if self._used or monotonic() - self._created > 180:
            raise ActionError("Action expired or already used. Review the portal before retrying.")
        self._used = True
        _check(self._page)
        try:
            await self._button.click(trial=True, timeout=_TIMEOUT)
            current = await self._button.evaluate(_VIEW)
        except Error:
            raise ActionError("Review screen no longer available. Start a new review.") from None
        if current != self._state:
            raise ActionError("Review screen changed. Start a new review.")
        try:
            await self._button.click(timeout=_TIMEOUT)
            success = re.compile(r"^\s*" + _SUCCESS[self._kind] + r"[!.]?\s*$")
            await self._page.get_by_text(success).first.wait_for(state="visible", timeout=7000)
            _check(self._page)
        except (Error, ActionError):
            return {
                "status": "unknown",
                "instruction": "Check Maccabi Online manually. Do not retry automatically.",
            }
        return {"status": "confirmed"}


async def _review(page: Page, button: Locator, preview: dict) -> PreparedAction:
    """Require one visible action with all requested details in its own panel."""
    _check(page)
    target = await _one(button)
    control = target.locator(
        "xpath=ancestor-or-self::*[self::button or self::a or @role='button'][1]"
    )
    if await control.count() != 1:
        raise ActionError("Cannot identify the review button.")
    handle = await control.element_handle(timeout=_TIMEOUT)
    state = await handle.evaluate(_VIEW)
    kind = preview["action"]
    expected = {"book": (_BOOK,), "message": (_SEND,), "cancel": _CANCEL}
    if not state or state[3].strip() not in expected[kind] or re.search(_SUCCESS[kind], state[1]):
        raise ActionError("No active, unambiguous review is available.")
    panels = await handle.evaluate("""button => {
        const panels = [];
        for (let el = button.parentElement; el && el !== document.body; el = el.parentElement) {
            const text = el.innerText?.trim();
            if (text?.length > 3000) break;
            if (text && text !== panels.at(-1)) panels.push(text);
        }
        return panels;
    }""")
    for panel in panels:
        if kind == "message":
            # The author's message cannot stand in for the selected doctor.
            question = re.compile(r"^" + re.escape(preview["message"]) + r"$", re.MULTILINE)
            if len(question.findall(panel)) != 1:
                continue
            metadata = question.sub("", panel)
            if not re.search("שאלה (?:בנושא אחר|לרופא/ה|לרופא)", metadata):
                continue
        else:
            metadata = panel
            if [_date(d) for d in _DATE.findall(panel)] != [preview["date"]]:
                continue
            if [_time(t) for t in _TIME.findall(panel)] != [preview["time"]]:
                continue
            if kind == "book":
                types = {
                    key
                    for key, labels in _VISITS.items()
                    if any(label in panel for label in labels)
                }
                if types != {preview["visit_type"]}:
                    continue
        if len(_PROVIDER.findall(metadata)) != 1:
            continue
        if not _matches_doctor(metadata, preview["doctor"]):
            continue
        if await handle.evaluate(_VIEW) != state:
            raise ActionError("The review changed. Start a new review.")
        return PreparedAction({**preview, "review": panel}, page, handle, state, kind)
    raise ActionError("The portal review does not uniquely match the requested details.")


async def _open_schedule(page: Page, doctor: str, visit_type: str) -> None:
    if visit_type not in _VISITS:
        raise ActionError("Choose במרפאה, טלפוני or וידאו.")
    _check(page)
    name = _doctor_label(page, doctor)
    if not await name.count():
        recent = page.get_by_text(re.compile(r"^זימון תור לרופאים/ות ומטפלים/ות אצלם ביקרת"))
        if await recent.count():
            await _click(page, recent)
    label = await _one(name)
    # Scope the navigation button to one provider, never the entire document.
    card = label.locator("xpath=ancestor::*[.//*[normalize-space(.)='זימון תור']][1]")
    if len(_PROVIDER.findall(await card.inner_text(timeout=_TIMEOUT))) != 1:
        raise ActionError("Ambiguous physician card. Select the doctor directly in Maccabi Online.")
    await _click(page, _text(card, "זימון תור"))
    await _one(_doctor_label(page, doctor))
    visit = _text(page, *_VISITS[visit_type])
    if not await visit.count():
        menu = _text(page, "מה סוג הביקור המבוקש?", "מה סוג הביקור המבוקש")
        if await menu.count():
            await _click(page, menu)
    # A preselected visit type appears beside the dropdown while the schedule
    # is already visible. Don't reopen the dropdown in that case.
    if not (await visit.count() == 1 and _DAY.search(await _body(page))):
        await _click(page, visit)
    await _one(page.get_by_text(_DAY).filter(visible=True))
    await _one(_doctor_label(page, doctor))


async def _slots(page: Page) -> list[tuple[Locator, dict]]:
    days = _DAY.findall(await _body(page))
    if len(days) != 1:
        raise ActionError("Cannot identify the displayed day.")
    heading = await _one(page.get_by_text(_DAY).filter(visible=True))
    choices = None
    for level in range(1, 6):
        panel = heading.locator(f"xpath=ancestor::*[{level}][not(self::body or self::html)]")
        if not await panel.count():
            break
        options = panel.get_by_text(re.compile("^" + _TIME.pattern + "$")).filter(visible=True)
        if await options.count():
            choices = options
            break
    if choices is None:
        return []
    slots = []
    for option in await choices.all():
        if await option.is_enabled():
            slots.append(
                (option, {"date": _date(days[0]), "time": _time(await option.inner_text())})
            )
    return slots


async def _periods(page: Page, doctor: str) -> AsyncIterator[list[tuple[Locator, dict]]]:
    """Inspect the selected day, including enabled time-of-day tabs if present."""
    day = _DAY.findall(await _body(page))
    yield await _slots(page)
    for name in ("בוקר", "צהריים", "ערב"):
        tab = page.get_by_role("tab", name=name, exact=True)
        if await tab.count() != 1 or not await tab.is_enabled():
            continue
        if await tab.get_attribute("aria-selected") == "true":
            continue
        await _click(page, tab)
        await _one(_doctor_label(page, doctor))
        if _DAY.findall(await _body(page)) != day:
            raise ActionError("The displayed day has changed. Refresh the schedule.")
        yield await _slots(page)


async def list_slots(page: Page, doctor: str, visit_type: str = "במרפאה") -> dict:
    """Read only the currently displayed day for a recent doctor."""
    await _open_schedule(page, doctor, visit_type)
    available = set()
    async for group in _periods(page, doctor):
        available.update((slot["date"], slot["time"]) for _, slot in group)
    return {
        "doctor": doctor,
        "visit_type": visit_type,
        "slots": [{"date": day, "time": time} for day, time in sorted(available)],
        "scope": "Visible times for one day only. Other days or periods may be available.",
    }


async def prepare_booking(
    page: Page, doctor: str, date: str, time: str, visit_type: str = "במרפאה"
) -> PreparedAction:
    slot = {"date": _date(date), "time": _time(time)}
    await _open_schedule(page, doctor, visit_type)
    matches: list[Locator] = []
    async for group in _periods(page, doctor):
        matches = [option for option, details in group if details == slot]
        if matches:
            break
    if len(matches) != 1:
        raise ActionError("Requested time not uniquely available in this view. Refresh slots.")
    exact_hour = slot["time"].removeprefix("0")
    await _click(page, matches[0].filter(has_text=re.compile(r"^0?" + exact_hour + "$")))
    # This is the intermediate step in Maccabi's guide. The next screen
    # requires the owner's acknowledgement of the visit instructions.
    if not await _text(page, _BOOK).count():
        if _DAY.search(await _body(page)) is None:
            raise ActionError("Could not verify the slot selection step.")
        await _click(page, _text(page, "זימון התור"))
    return await _review(
        page,
        _text(page, _BOOK),
        {
            "action": "book",
            "doctor": doctor,
            "visit_type": visit_type,
            **slot,
        },
    )


async def _upcoming(page: Page) -> list[tuple[Locator, dict]]:
    content = await _body(page)
    if not re.search(r"תורים עתידיים|תור עתידי", content):
        raise ActionError("Open upcoming appointments in Maccabi Online first.")
    if re.search(r"(?:אין (?:לך )?|לא נמצאו )תורים עתידיים", content):
        return []
    labels = page.get_by_text(_DATE).filter(visible=True)
    await labels.first.wait_for(timeout=_TIMEOUT)
    items = []
    for label in await labels.all():
        for depth in range(8):
            row = (
                label
                if depth == 0
                else label.locator(f"xpath=ancestor::*[{depth}][not(self::body or self::html)]")
            )
            if not await row.count():
                break
            text = (await row.inner_text()).strip()
            dates, times = _DATE.findall(text), _TIME.findall(text)
            if len(text) > 650 or len(dates) > 1 or len(times) > 1:
                break
            if dates and times and _PROVIDER.search(text):
                items.append(
                    (row, {"date": _date(dates[0]), "time": _time(times[0]), "details": text})
                )
                break
    if not items:
        raise ActionError("No recognized physician appointments. Check the portal manually.")
    return items


def _redact_contacts(text: str) -> str:
    """Remove email, phone and ID strings from snippets returned to the agent."""
    text = re.sub(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", text)
    text = re.sub(r"[^\s@|:]+@[^\s@|:]+", "[redacted]", text)
    text = re.sub(r"\*\d{3,6}|\d{3,6}\*", "[redacted]", text)
    return re.sub(r"[+(]?\d(?:[() .\-־–]*\d){6,}", "[redacted]", text)


async def list_appointments(page: Page) -> dict:
    appointments = await _upcoming(page)
    return {
        "appointments": [
            {**item, "details": _redact_contacts(item["details"])} for _, item in appointments[:20]
        ],
        "truncated": len(appointments) > 20,
        "scope": "Visible physician appointments only. Other appointments may be omitted.",
    }


async def prepare_cancellation(page: Page, doctor: str, date: str, time: str) -> PreparedAction:
    slot = {"date": _date(date), "time": _time(time)}
    matches = [
        row
        for row, item in await _upcoming(page)
        if item["date"] == slot["date"]
        and item["time"] == slot["time"]
        and _matches_doctor(item["details"], doctor)
    ]
    if len(matches) != 1:
        raise ActionError("Appointment missing or ambiguous. No cancellation attempted.")
    row = matches[0]
    cancel = _text(row, *_CANCEL)
    if not await cancel.count():
        # The date opens appointment details. Never press a cancellation button in prepare.
        date_label = await _one(row.get_by_text(_DATE).filter(visible=True))
        if await date_label.evaluate("""el => {
            const control = el.closest("button, a, [role=button]") || el;
            return /ביטול|לבטל|שינוי|עריכת/.test(control.innerText + control.ariaLabel);
        }"""):
            raise ActionError("Cannot safely open appointment details.")
        await _click(page, date_label)
        cancel = _text(page, *_CANCEL)
    return await _review(page, cancel, {"action": "cancel", "doctor": doctor, **slot})


async def prepare_message(page: Page, doctor: str, message: str) -> PreparedAction:
    """Prepare a single free-text question. Never select a prescription or document topic."""
    if (
        not message.strip()
        or len(message) > 250
        or re.search(r"[~{}<>&/]", message)
        or _CONTROLS.search(message)
    ):
        raise ActionError("Use a question of 1–250 characters without ~ { } < > & / or controls.")
    _check(page)
    _name(doctor)
    start = _text(page, "שליחת בקשה לרופא/ה בנושאים:", "שליחת בקשה לרופא/ה")
    if await start.count():
        await _click(page, start)
    label = await _one(_doctor_label(page, doctor))
    topic = _text(page, "שאלה בנושא אחר", "שאלה לרופא/ה", "שאלה לרופא")
    if not await topic.count():
        await _click(page, label)
    await _click(page, topic)
    box = await _one(page.locator("textarea:visible"))
    await _one(_doctor_label(page, doctor))
    if len(_PROVIDER.findall(await _body(page))) != 1:
        raise ActionError("Cannot verify a single selected physician for this question.")
    if await box.input_value():
        raise ActionError("There is already a draft. Review it in Maccabi Online.")
    await box.fill(message, timeout=_TIMEOUT)
    if await box.input_value() != message:
        raise ActionError("The portal changed or truncated the question.")
    await _click(page, _text(page, "המשך"))
    return await _review(
        page,
        _text(page, _SEND),
        {
            "action": "message",
            "doctor": doctor,
            "message": message,
        },
    )
