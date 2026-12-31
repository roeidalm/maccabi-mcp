"""Read the public Hebrew provider directory in a fresh, anonymous browser."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from datetime import date
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlencode, urlsplit

from bs4 import BeautifulSoup, Tag
from playwright.async_api import Error, Page, async_playwright

_FORM = "https://serguide.maccabi4u.co.il/heb/doctors/"
_RESULTS = _FORM + "doctorssearchresults/"
_INFO = _RESULTS + "doctorsinfopage/"
_NAME = re.compile(r"""[א-תA-Za-z][א-תA-Za-z׳'״". -]{1,78}""")
_TITLE = re.compile(r"""^(?:ד["״׳']?ר|פרופ[׳']?)\s+""")
_CODE = re.compile("[0-9]{1,8}")
# Only the latest public results page, never any submitted names or other query text.
_recent: tuple[float, tuple[dict, ...]] = (0, ())
_ALIASES = {
    "משפחה": "משפחה,פנימית וכללית",
    "עור": "עור ומין",
    "נשים": "גינקולוגיה/נשים",
    "אורטופדיה": "אורתופדיה",
    "תל אביב": "תל אביב - יפו",
    "יפו": "תל אביב - יפו",
}


def _text(node: Tag, selector: str) -> str:
    match = node.select_one(selector)
    return " ".join(match.get_text(" ", strip=True).split()) if match else ""


def _profile(card: Tag) -> str | None:
    link = card.select_one(".docPropTitle[href]")
    if not link:
        return None
    # Retain only the public doctor key, never the request ID or arbitrary href.
    url = urlsplit(str(link["href"]))
    if url.path != urlsplit(_INFO).path or url.netloc or url.scheme:
        return None
    key = parse_qs(url.query).get("ItemKeyIndex", [""])[0]
    return _INFO + "?ItemKeyIndex=" + key if re.fullmatch("[a-fA-F0-9]{32,256}", key) else None


def _availability(card: Tag) -> list[dict]:
    slots = []
    for node in card.select(".orderButtonGap .contactDetailsAns"):
        text = node.get_text(" ", strip=True)
        match = re.search(r"\b(\d{1,2})/(\d{1,2})/((?:20)?\d{2})\b", text)
        day = None
        if match:
            d, m, y = map(int, match.groups())
            try:
                day = date(2000 + y % 100, m, d).isoformat()
            except ValueError:
                pass
        kind = _text(node.parent, ".contactDetailsTxt").rstrip(":")
        slots.append({"visit_type": kind or None, "date": day, "display": text})
    return slots


def _doctor(card: Tag) -> dict:
    name = _text(card, ".docPropTitle")
    address = _text(card, ".sectionDoc > .t_G_1_BF.disNoneMobile + .t_G_1")
    if not name:
        raise ValueError("Unrecognized directory entry")
    phones = []
    for row in card.select(".contactDetailsWrap"):
        label = _text(row, ".contactDetailsTxt").rstrip(":")
        if label in ("טלפון", "זימון תורים"):
            phones.append({"type": label, "number": _text(row, ".contactDetailsAns")})
    profile = _profile(card)
    # These are opt-in links only. No requests go to map or review sites.
    return {
        "name": name,
        "specialty": _text(card, ".docPropSubTitle"),
        "address": address or None,
        "phones": phones,
        "notices": [el.get_text(" ", strip=True) for el in card.select(".docResualtList li")],
        "next_appointments": _availability(card),
        "profile_url": profile,
        "doctor_key": profile.split("=", 1)[1] if profile else None,
        "booking_button_shown": "זימון תור" in _text(card, ".zimunButtons"),
        "map_url": (
            "https://www.google.com/maps/search/?" + urlencode({"api": 1, "query": address})
        )
        if address
        else None,
        "review_search_url": "https://www.google.com/search?"
        + urlencode({"q": f"{name} חוות דעת פורום"}),
    }


def _parse_results(html: str, limit: int) -> dict:
    dom = BeautifulSoup(html, "html.parser")
    cards = dom.select(".docResualtWrap")
    if not cards and _text(dom, "h2") == "לא נמצאו רופאים":
        return {"status": "no_matches", "doctors": []}
    if not cards:
        raise ValueError("Unrecognized directory response")
    doctors = [_doctor(card) for card in cards]
    doctors.sort(
        key=lambda doc: min(
            (when["date"] for when in doc["next_appointments"] if when["date"]),
            default="9999-12-31",
        )
    )
    return {
        "status": "ok",
        "summary": _text(dom, "h2"),
        "coverage": "First page of the selected directory tab. Dates may change after sign-in.",
        "doctors": doctors[:limit],
    }


def _choices(script: str) -> dict:
    # Labels and codes backing the two public drop-downs. Never evaluate page code.
    raw = script.split("window.__INITIAL_STATE__", 1)[1].lstrip().removeprefix("=").lstrip()
    state, _ = json.JSONDecoder().raw_decode(raw)
    data = state["settings"]["doctors"]["Data"]
    return {"City": data["Cities"], "Field": data["Fields"]}


def _resolve(value: str, choices: list[dict]) -> tuple[str | None, list[str]]:
    def normalized(text: str) -> str:
        return re.sub(r"[\s,׳'״\"-]", "", text)

    query = normalized(_ALIASES.get(value, value))
    if not query:
        return None, []
    matches = []
    for choice in choices:
        label, code = choice["V"], choice["K"]
        if not isinstance(label, str) or not _CODE.fullmatch(str(code)):
            continue
        if query == normalized(label):
            return str(code), []
        if query in normalized(label):
            matches.append(label)
    # A partial string can suggest an option, but never selects one remotely.
    return None, matches[:10]


def _local_matches(name: str, limit: int) -> dict:
    def words(value: str) -> set[str]:
        return set(re.findall("[א-תa-z]+", _TITLE.sub("", value).casefold()))

    expires, listing = _recent
    wanted = words(name)
    doctors = (
        [doc for doc in listing if wanted and wanted.issubset(words(doc["name"]))]
        if expires > monotonic()
        else []
    )
    if not doctors:
        return {
            "status": "refine_search",
            "instruction": "Name filtering is local to one public results page. "
            "Select a Hebrew city or specialty to narrow the directory.",
            "doctors": [],
        }
    return {
        "status": "ok",
        "coverage": "Filtered locally on one recent public page. Verify live dates separately.",
        "doctors": doctors[:limit],
    }


async def _search(page: Page, name: str, specialty: str, city: str, limit: int) -> dict:
    global _recent
    if not (specialty or city):
        return _local_matches(name, limit)
    params = {"PageNumber": "1"}
    response = await page.goto(_FORM, wait_until="domcontentloaded")
    if response and response.status == 403:
        return {"status": "directory_access_denied", "source": _FORM}
    if page.url.split("?", 1)[0] != _FORM:
        raise ValueError("Unexpected directory location")
    script = page.locator("xpath=//script[contains(., 'window.__INITIAL_STATE__')]").first
    choices = _choices(await script.text_content() or "")
    for field, query in (("City", city), ("Field", specialty)):
        if not query:
            continue
        code, options = _resolve(query, choices[field])
        if not code:
            return {
                "status": "refine_search",
                "field": "city" if field == "City" else "specialty",
                "suggestions": options,
                "source": _FORM,
            }
        params[field] = code
    url = _RESULTS + "?" + urlencode(params)
    response = await page.goto(url, wait_until="domcontentloaded")
    if response and response.status == 403:
        return {"status": "directory_access_denied", "source": _FORM}
    await page.locator(".docResualtWrap, h2[aria-live=polite]").first.wait_for()
    if page.url.split("?", 1)[0] != _RESULTS:
        raise ValueError("Unexpected directory location")
    result = _parse_results(await page.content(), 100)
    _recent = (monotonic() + 300, tuple(result["doctors"]))
    if name and result["doctors"]:
        result = _local_matches(name, limit)
    else:
        result["doctors"] = result["doctors"][:limit]
    return {**result, "source": url}


async def search_doctors(
    name: str = "", specialty: str = "", city: str = "", limit: int = 10
) -> dict:
    """Read up to ten results. Names only filter a recently fetched page locally."""
    if any(not isinstance(q, str) for q in (name, specialty, city)):
        return {"status": "invalid_query"}
    name, specialty, city = (" ".join(q.split()) for q in (name, specialty, city))
    name = _TITLE.sub("", name)
    specialty = re.sub(r"^(?:רופא|רופאת|רפואת)\s+", "", specialty)
    if (
        type(limit) is not int
        or not 1 <= limit <= 10
        or not (name or specialty or city)
        or (name and not _NAME.fullmatch(name))
        or any(
            q and not re.fullmatch(r"""[א-ת][א-ת׳'״" ,()/.-]{1,78}""", q) for q in (specialty, city)
        )
    ):
        return {
            "status": "invalid_query",
            "instruction": "Use a physician name, Hebrew "
            "specialty or city, and limit 1-10. Never provide patient details.",
        }
    if not (specialty or city):
        return _local_matches(name, limit)
    try:
        async with async_playwright() as p:
            channel = os.getenv("MACCABI_BROWSER_CHANNEL") or None
            if (
                not channel
                and sys.platform == "darwin"
                and not Path(p.chromium.executable_path).is_file()
            ):
                channel = "chrome"
            browser = await p.chromium.launch(channel=channel, chromium_sandbox=True)
            try:
                context = await browser.new_context(
                    locale="he-IL", timezone_id="Asia/Jerusalem", accept_downloads=False
                )
                page = await context.new_page()
                page.set_default_timeout(55_000)
                async with asyncio.timeout(100):
                    return await _search(page, name, specialty, city, limit)
            finally:
                await browser.close()
    except (Error, TimeoutError, ValueError, KeyError, TypeError, IndexError):
        # Never include browser exceptions, cookies or response bodies in logs/results.
        return {"status": "directory_unavailable", "source": _FORM}
