"""Read public lab branches and their catalogues. No account or referral input."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import sys
from pathlib import Path
from time import monotonic, time
from urllib.parse import parse_qs, urlencode, urlsplit

from bs4 import BeautifulSoup, Tag
from playwright.async_api import Error, Page, async_playwright

from .directory import _resolve, _text

_FORM = "https://serguide.maccabi4u.co.il/heb/labsandtherapists/"
_RESULTS = _FORM + "labsandtherapistssearchresults/"
_INFO = _RESULTS + "labsandtherapistsinfopage/"
_FIELD = "168"
_KEY = re.compile("[A-Fa-f0-9]{32,256}")
_DEPARTMENT = {"שירותי מעבדה", "שרותי מעבדה"}
_POLICY = "https://www.maccabi4u.co.il/eligibilites/20763/"
# Keep only public options and issued keys in memory, never the submitted city.
_cities: tuple[float, list[dict]] = (0, [])
_issued: dict[str, tuple[float, str]] = {}
_CATALOG = Path("/var/cache/maccabi-catalog")
_MAX_PAGE_BYTES = 4 * 1024 * 1024


def _catalog_owners() -> set[int]:
    import pwd

    try:
        return {0, pwd.getpwnam("maccabi-public").pw_uid}
    except KeyError:
        return {0}


def _catalog_keys(page: int, directory: int, owners: set[int]) -> list[str]:
    # Separate, short-lived MCP workers can share the public refresh service's
    # snapshots. Never accept a path, filename or lookup URL from a caller.
    fd = os.open(
        f"pages-{page}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
    )
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(fd)
        if (
            not stat.S_ISREG(meta.st_mode)
            or meta.st_uid not in owners
            or meta.st_mode & 0o022
            or not 0 <= time() - meta.st_mtime < 86400
            or not 0 < meta.st_size <= _MAX_PAGE_BYTES
        ):
            return []
        data = json.loads(stream.read(_MAX_PAGE_BYTES))
    if not isinstance(data, dict) or data.get("status") != "ok" or data.get("page_number") != page:
        return []
    source = data.get("source")
    pattern = re.escape(_RESULTS) + rf"\?Field={_FIELD}&City=[0-9]{{1,8}}&PageNumber={page}"
    if not isinstance(source, str) or not re.fullmatch(pattern, source):
        return []
    rows = data.get("laboratories")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 10:
        return []
    keys = [row.get("branch_key") for row in rows if isinstance(row, dict)]
    if len(keys) != len(rows) or any(not isinstance(k, str) or not _KEY.fullmatch(k) for k in keys):
        return []
    return keys


def _listed_key(value: str) -> str | None:
    """Resolve to the original directory spelling. Never send caller-controlled casing."""
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        return None
    target = value.lower()
    issued = _issued.get(target)
    if issued and issued[0] > monotonic():
        return issued[1]
    try:
        owners = _catalog_owners()
        parent = os.open(_CATALOG, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except (OSError, ImportError, AttributeError):
        return None
    try:
        meta = os.fstat(parent)
        if meta.st_uid not in owners or meta.st_mode & 0o022:
            return None
        for page in range(1, 11):
            try:
                keys = _catalog_keys(page, parent, owners)
            except (OSError, ValueError, RecursionError):
                continue
            for key in keys:
                if key.lower() == target:
                    return key
        return None
    finally:
        os.close(parent)


def _phone(node: Tag) -> str | None:
    for row in node.select(".contactDetailsWrap"):
        if _text(row, ".contactDetailsTxt").rstrip(": ") in {"טלפון", "זימון תורים"}:
            return _text(row, ".contactDetailsAns") or None
    return None


def _parse_cards(html: str) -> dict:
    dom = BeautifulSoup(html, "html.parser")
    entries = []
    for card in dom.select(".docResualtWrap"):
        if _text(card, ".docPropSubTitle") not in _DEPARTMENT:
            continue
        a = card.select_one(".docPropTitle[href]")
        if not a:
            continue
        url = urlsplit(str(a["href"]))
        if url.scheme or url.netloc or url.path != urlsplit(_INFO).path:
            continue
        keys = parse_qs(url.query).get("ItemKeyIndex", [])
        if len(keys) != 1 or not _KEY.fullmatch(keys[0]):
            continue
        address = _text(card, ".sectionDoc > .t_G_1_BF.disNoneMobile + .t_G_1")
        entries.append(
            {
                "branch_key": keys[0],
                "name": _text(card, ".docPropTitle"),
                "address": address or None,
                "phone": _phone(card),
            }
        )
    summary = _text(dom, "h2")
    if not entries and not summary.startswith("לא נמצאו"):
        raise ValueError("Unrecognized laboratory results")
    more = any(
        link.get_text(strip=True) == "הבא"
        and link.get("aria-disabled") != "true"
        and "disabled" not in link.get("class", [])
        for link in dom.select("a[href]")
    )
    return {
        "status": "ok" if entries else "no_matches",
        "summary": summary,
        "laboratories": entries,
        "next_page": bool(entries and more),
    }


def _state(dom: BeautifulSoup) -> dict:
    for node in dom.select("script"):
        _, sep, raw = node.get_text().partition("window.__INITIAL_STATE__")
        if sep:
            return json.JSONDecoder().raw_decode(raw.lstrip().removeprefix("=").lstrip())[0]
    raise ValueError("Missing public directory data")


def _parse_detail(html: str, branch_key: str | None = None) -> dict:
    dom = BeautifulSoup(html, "html.parser")
    if _text(dom, "h2") not in _DEPARTMENT:
        raise ValueError("Unexpected service")
    info = _state(dom)["info"]
    data = info["infoResults"]
    returned = info.get("infoResultsPreviousParams", {}).get("ItemKeyIndex")
    if branch_key and returned and returned.lower() != branch_key.lower():
        raise ValueError("Unexpected branch")
    if _FIELD not in {str(x) for x in data.get("ProfAreas", [])}:
        raise ValueError("Unexpected service code")
    hours = []
    for row in dom.select(".ActivityTimeColWrap"):
        cells = [
            " ".join(c.get_text(" ", strip=True).split()) for c in row.select(".ActivityTimeCol")
        ]
        if len(cells) >= 3 and cells[0] != "יום":
            hours.append(" ".join(cells).strip())
    notes = [
        row["Remark_Text"]
        for name in (
            "ContactRemarks",
            "GeneralRemarks",
            "NoticeRemarks",
            "ProfessionRemarks",
            "NameRemarks",
            "BoldComments",
        )
        for row in (data.get(name) or [])
        if isinstance(row, dict) and row.get("Remark_Text")
    ]
    catalog = []
    for item in data.get("Treatments") or []:
        name = item.get("Sg_Treat_Name")
        if name:
            remarks = [s for s in item.get("Remark_Text") or [] if isinstance(s, str) and s]
            catalog.append(" | ".join([name, *remarks]))
    return {
        "status": "ok" if hours and catalog else "partial",
        "name": data["Service_Name"],
        "address": data["Full_Adress"],
        "phone": _phone(dom),
        "hours": hours,
        "referral": data.get("Referring_Text"),
        "notices": notes,
        "booking_policy": _POLICY,
        "booking": "Most routine morning labs are walk-in. Check branch notices and test exceptions.",
        "coverage": "Check names, specimen types and remarks privately. Similar components do not confirm a panel. Unlisted tests are unverified.",
        "catalog": catalog,
    }


async def _visit(page: Page, url: str, selector: str) -> str:
    response = await page.goto(url, wait_until="commit")
    if response and response.status >= 400:
        raise ValueError("Directory not available")
    await page.locator(selector).first.wait_for(state="attached")
    if page.url.split("?", 1)[0] != url.split("?", 1)[0]:
        raise ValueError("Unexpected page")
    return await page.content()


async def _search(page: Page, city: str, page_number: int) -> dict:
    global _cities, _issued
    expires, choices = _cities
    if monotonic() >= expires or not choices:
        html = await _visit(
            page,
            _FORM + "?Field=" + _FIELD,
            "xpath=//script[contains(., 'window.__INITIAL_STATE__')]",
        )
        settings = _state(BeautifulSoup(html, "html.parser"))["settings"]
        choices = settings["labsandtherapists"]["Data"]["Cities"]
        _cities = (monotonic() + 3600, choices)
    code, suggestions = _resolve(city, choices)
    if not code:
        parts = [v["K"] for v in choices if city in v["V"].split(" - ")]
        if len(parts) != 1:
            return {"status": "refine_search", "suggestions": suggestions}
        code = parts[0]
    if not re.fullmatch("[0-9]{1,8}", str(code)):
        raise ValueError("Invalid city")
    # Only the directory's numeric city and field identifiers leave the process.
    url = _RESULTS + "?" + urlencode({"Field": _FIELD, "City": code, "PageNumber": page_number})
    html = await _visit(
        page, url, ".docResualtWrap .docPropTitle[href], h2[aria-live=polite]:has-text('לא נמצאו')"
    )
    result = _parse_cards(html)
    count = re.search(r"נמצאו\s+(\d+)", result["summary"])
    if count:
        result["next_page"] = page_number * 10 < int(count[1])
    if page_number == 10 and result["next_page"]:
        result.update(next_page=False, truncated=True)
    now = monotonic()
    _issued = {k: v for k, v in _issued.items() if v[0] > now}
    for row in result["laboratories"]:
        key = row["branch_key"]
        _issued[key.lower()] = (now + 3600, key)
    while len(_issued) > 2048:
        del _issued[next(iter(_issued))]
    return {**result, "source": url, "page_number": page_number}


async def _lookup(*, city: str = "", page_number: int = 1, key: str = "") -> dict:
    url = _INFO + "?ItemKeyIndex=" + key if key else _FORM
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
                async with asyncio.timeout(115):
                    ctx = await browser.new_context(
                        locale="he-IL", timezone_id="Asia/Jerusalem", accept_downloads=False
                    )
                    page = await ctx.new_page()
                    page.set_default_timeout(55000)
                    if not key:
                        return await _search(page, city, page_number)
                    html = await _visit(page, url, ".ActivityTimeColWrap .ActivityTimeCol")
                    return {**_parse_detail(html, key), "source": url}
            finally:
                await browser.close()
    except (Error, TimeoutError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        # Never include request or browser exception details.
        return {"status": "directory_unavailable", "source": url}


async def search_laboratories(city: str, page_number: int = 1) -> dict:
    if not isinstance(city, str):
        return {"status": "invalid_query"}
    city = " ".join(city.split())
    if (
        not re.fullmatch(r"""[א-ת][א-ת׳'״" ().-]{1,78}""", city)
        or type(page_number) is not int
        or not 1 <= page_number <= 10
    ):
        return {"status": "invalid_query"}
    return await _lookup(city=city, page_number=page_number)


async def laboratory_details(branch_key: str) -> dict:
    key = _listed_key(branch_key)
    if not key:
        return {
            "status": "invalid_query",
            "instruction": "Choose a key from a recent public laboratory listing.",
        }
    return await _lookup(key=key)
