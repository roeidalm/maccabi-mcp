"""Read only dated, explicitly labelled lab results. Never infer a date from page order."""

from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
from collections.abc import Iterator
from datetime import date
from pathlib import Path

from bs4 import BeautifulSoup, Tag

# Search synonyms, not a dictionary of clinically interchangeable tests.
_ALIASES = (
    ("hba1c", "hb a1c", "hgb a1c", "hemoglobin a1c", "a1c", "המוגלובין מסוכרר", "המוגלובין מסוכר"),
    ("hgb", "hb", "hemoglobin", "haemoglobin", "המוגלובין"),
    (
        "glucose",
        "glucose b",
        "blood glucose",
        "glucose blood",
        "glucose fasting",
        "גלוקוז",
        "גלוקוז בדם",
        "סוכר",
        "סוכר בדם",
    ),
    ("fe iron", "iron", "ברזל"),
    ("ferritin", "פריטין"),
    ("vitamin b12", "vit b12", "b12", "ויטמין b12", "ויטמין בי 12"),
    (
        "vitamin d",
        "vitamin d 25 oh",
        "vitamin d 25 hydroxy",
        "25 oh vitamin d",
        "vit d",
        "ויטמין d",
        "ויטמין די",
    ),
    ("tsh", "thyroid stimulating hormone", "הורמון מגרה תירואיד"),
    ("hdl", "hdl cholesterol", "cholesterol hdl", "כולסטרול hdl"),
    ("ldl", "ldl cholesterol", "cholesterol ldl", "ldl cholesterol calc", "כולסטרול ldl"),
    ("cholesterol", "total cholesterol", "cholesterol total", "כולסטרול", "כולסטרול כללי"),
    ("triglycerides", "טריגליצרידים"),
    ("creatinine", "creatinine b", "creatinine blood", "קריאטינין", "קראטינין"),
    ("cbc", "complete blood count", "ספירת דם"),
)
_HEADERS = {
    "date": (
        "date",
        "test date",
        "collected",
        "collection date",
        "תאריך",
        "תאריך הבדיקה",
        "תאריך בדיקה",
        "תאריך ביצוע",
        "תאריך ביצוע הבדיקה",
        "תאריך לקיחה",
        "תאריך דגימה",
        "מועד הבדיקה",
    ),
    "name": (
        "name",
        "test",
        "test name",
        "analyte",
        "שם בדיקה",
        "שם הבדיקה",
        "הבדיקה",
        "בדיקה",
        "מדד",
        "שם המדד",
        "סוג בדיקה",
        "סוג הבדיקה",
    ),
    "value": (
        "value",
        "result",
        "test result",
        "תוצאה",
        "תוצאת הבדיקה",
        "תוצאת בדיקה",
        "ערך",
        "תוצאה אחרונה",
        "תוצאה ויחידות",
    ),
    "unit": ("unit", "units", "יחידה", "יחידות", "יחידות מידה", "יחידת מידה"),
    "reference_range": (
        "reference range",
        "range",
        "normal range",
        "טווח",
        "טווח ערכים",
        "טווח הנורמה",
        "טווח תקין",
        "טווח ערכים תקין",
        "ערכי ייחוס",
        "ערכי יחוס",
    ),
}
_DATE = r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{4})"
_TABLE = 'table, [role="table"], [role="grid"]'
_DATE_LABEL = re.compile(
    rf"(?:תאריך (?:ביצוע )?ה?בדיקה|תאריך (?:לקיחה|דגימה)|test date)\s*[:\-]?\s*({_DATE})(?!\d)",
    re.IGNORECASE,
)
_MAX_BYTES = 8 * 1024 * 1024


def _text(value: object) -> str:
    if not isinstance(value, (str, float, int)) or isinstance(value, bool):
        return ""
    # Remove directional controls without altering inequalities, units or decimal places.
    return " ".join(re.sub(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069]", "", str(value)).split())


def _key(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(
        re.findall(r"[^\W_]+", "".join(x for x in folded if not unicodedata.combining(x)))
    )


_FIELDS = {_key(label): field for field, labels in _HEADERS.items() for label in labels}
_GROUPS = {_key(label).replace(" ", ""): i for i, group in enumerate(_ALIASES) for label in group}


def _matches(query: str, name: str) -> bool:
    name = _key(name)
    group = _GROUPS.get(query.replace(" ", ""))
    if group is not None:
        # Avoid matching Hemoglobin A1c for Hb or Non-HDL for HDL.
        name = re.sub(r" (?:קוד בדיקה )?\d{4,6}$", "", name)
        name = re.sub(r" (?:בדם|blood|serum)$", "", name)
        return _GROUPS.get(name.replace(" ", "")) == group
    return f" {query} " in f" {name} "


def _iso_day(raw: str) -> str | None:
    found = re.fullmatch(rf"({_DATE})(?:[ T]\d{{1,2}}:\d{{2}}(?::\d{{2}})?)?", raw)
    if not found:
        return None
    parts = found[1]
    try:
        if parts[:4].isdigit():
            return date.fromisoformat(parts).isoformat()
        day, month, year = map(int, re.split(r"[/.-]", parts))
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _bound(raw: str | None) -> str | None:
    if raw is None:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw) or not _iso_day(raw):
        raise ValueError("Use ISO calendar dates (YYYY-MM-DD).")
    return raw


def _table_day(table: Tag) -> str:
    """A detail table can have a single labelled collection date in its heading."""
    heading = table.find("caption", recursive=False) or table.find_previous_sibling()
    if not heading or heading.name not in {"caption", "h1", "h2", "h3", "h4", "h5", "h6", "header"}:
        return ""
    days = _DATE_LABEL.findall(_text(heading.get_text(" ", strip=True)))
    return days[0] if len(days) == 1 else ""


def _html_rows(html: str) -> Iterator[dict]:
    doc = BeautifulSoup(html, "html.parser")
    for hidden in doc.select(
        'script, style, template, noscript, [hidden], [aria-hidden="true"], '
        '[style*="display:none" i], [style*="display: none" i]'
    ):
        hidden.decompose()
    # One accessible result card at a time. Ignore lists with repeated fields.
    for card in doc.select("dl"):
        item = {}
        for term in card.find_all("dt", recursive=False):
            key = _FIELDS.get(_key(term.get_text(" ", strip=True)))
            field = term.find_next_sibling()
            if key in item:
                break
            if key and field and field.name == "dd":
                item[key] = _text(field.get_text(" ", strip=True))
        else:
            if "name" in item and "date" in item:
                yield item
    for table in doc.select(_TABLE):
        columns: list[str | None] = []
        day = _table_day(table)
        for row in table.select('tr, [role="row"]'):
            if row.find_parent(
                lambda tag: tag.name == "table" or tag.get("role") in ("table", "grid")
            ) is not table or row.select_one(_TABLE):
                continue
            cells = row.select(
                ':scope > th, :scope > td, :scope > [role="cell"], '
                ':scope > [role="gridcell"], :scope > [role="columnheader"], :scope > [role="rowheader"]'
            )
            texts = [_text(cell.get_text(" ", strip=True)) for cell in cells]
            headers = [_FIELDS.get(_key(text)) for text in texts]
            if "name" in headers and ("date" in headers or "value" in headers):
                columns = headers
                continue
            keys = columns or [
                _FIELDS.get(_key(str(cell.get("data-title") or cell.get("data-label") or "")))
                for cell in cells
            ]
            fields = [key for key in keys if key]
            if "name" not in keys or len(keys) != len(texts) or len(fields) != len(set(fields)):
                continue
            item = {key: text for key, text in zip(keys, texts) if key}
            if "value" in item:
                item.setdefault("date", day)
            yield item


def _file_rows(path: Path) -> Iterator[dict]:
    """Use only server-configured, bounded, UTF-8 files. Don't return paths or raw errors."""
    try:
        if path.suffix.lower() not in {".csv", ".json"} or not path.is_file():
            raise ValueError
        with path.open("rb") as handle:
            content = handle.read(_MAX_BYTES + 1)
        if len(content) > _MAX_BYTES:
            raise ValueError
        text = content.decode("utf-8-sig")
        if path.suffix.lower() == ".json":
            data = json.loads(text, parse_float=str, parse_int=str)
            if not isinstance(data, list):
                raise ValueError
        else:
            data = csv.DictReader(io.StringIO(text, newline=""), strict=True)
            if data.fieldnames and len(set(data.fieldnames)) != len(data.fieldnames):
                raise ValueError
        for row in data:
            if not isinstance(row, dict) or None in row:
                raise ValueError
            item = {}
            for label, raw in row.items():
                field = _FIELDS.get(_key(label))
                if field in item:
                    raise ValueError
                if field:
                    item[field] = _text(raw)
            yield item
    except (OSError, csv.Error, ValueError, RecursionError):
        raise ValueError(
            "Cannot read configured lab file. Check UTF-8 CSV/JSON format and 8 MiB limit."
        ) from None


def normalized_results(pages: list[str]) -> tuple[list[dict], int]:
    """Keep explicitly labeled fields only. Never archive HTML, cookies or links."""
    records, skipped = [], 0
    for page in pages:
        for row in _html_rows(page):
            day = _iso_day(row.get("date", ""))
            if day and row.get("name") and all(len(v) <= 256 for v in row.values()):
                records.append({**row, "date": day})
            else:
                skipped += 1
    return records, skipped


def search_labs(
    query: str,
    *,
    pages: list[str] | None = None,
    file: Path | None = None,
    stored: list[dict] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 10,
    include_values: bool = False,
) -> dict:
    """Search one person's visible pages OR configured file. Dates are inclusive."""
    if sum(x is not None for x in (pages, file, stored)) > 1:
        raise ValueError("Choose one lab source per search.")
    if not 1 <= limit <= 100:
        raise ValueError("Use a limit between 1 and 100.")
    start, end = _bound(date_from), _bound(date_to)
    if start and end and start > end:
        raise ValueError("date_from must not be after date_to.")
    term = _key(_text(query))
    if not term or len(query) > 120:
        raise ValueError("Provide a test name up to 120 characters.")
    if stored is not None:
        rows = iter(stored)
        source = "encrypted_archive"
    elif file is not None:
        rows = _file_rows(Path(file))
        source = "local_file"
    else:
        rows = (row for page in pages or [] for row in _html_rows(page))
        source = "portal_pages"
    matches = []
    readable = skipped = 0
    for row in rows:
        day = _iso_day(row.get("date", ""))
        name = row.get("name", "")
        if not day or not name or any(len(v) > 256 for v in row.values()):
            skipped += 1
            continue
        readable += 1
        if (start and day < start) or (end and day > end) or not _matches(term, name):
            continue
        match = {"date": day, "name": name, "source": source}
        if stored is not None:
            match["last_seen_at"] = row["last_seen_at"]
        if include_values:
            for key in ("value", "unit", "reference_range"):
                match[key] = row.get(key) or None
        matches.append(match)
    matches.sort(key=lambda result: result["date"], reverse=True)
    return {
        "status": "ok" if matches else "no_match" if readable else "no_readable_rows",
        "scope": source,
        "coverage": "Only readable rows in this source. Missing results do not rule out prior testing.",
        "skipped_rows": skipped,
        "count": len(matches),
        "latest": matches[0] if matches else None,
        "multiple_on_latest_day": len(matches) > 1 and matches[0]["date"] == matches[1]["date"],
        "matches": matches[:limit],
        "truncated": len(matches) > limit,
    }
