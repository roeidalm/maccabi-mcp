"""One encrypted archive for one approved account. Only the owner daemon opens it."""

from __future__ import annotations

import hmac
import re
import secrets
from datetime import UTC, datetime

from . import archive, collector
from .labs import normalized_results, search_labs

_WARNING = (
    "Saved observations only. Report the sync time and any failed or limited coverage. "
    "Past results may be corrected or withdrawn. Verify changing information in Maccabi."
)
_LAB_ARGS = {"query", "date_from", "date_to", "limit", "include_values"}


class OwnerMismatch(Exception):
    """Do not mix accounts, selected profiles or their history."""


def _now():
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _read():
    data = archive.load()
    if data is not None and (
        data.get("format") != 1
        or not isinstance(data.get("sections"), dict)
        or not isinstance(data.get("account"), dict)
        or not isinstance(data.get("profile"), str)
    ):
        raise archive.ArchiveError
    return data


def account_binding(ident: str) -> dict | None:
    """Keep only a per-archive comparison value, never the login identifier."""
    if not archive.configured():
        return None
    data = _read()
    salt = data["account"]["salt"] if data else secrets.token_hex(32)
    tag = hmac.digest(bytes.fromhex(salt), ident.encode("ascii"), "sha256").hex()
    if data and not hmac.compare_digest(data["account"]["tag"], tag):
        raise OwnerMismatch
    return {"salt": salt, "tag": tag}


def check_profile(account, profile):
    data = _read()
    if (
        not account
        or not profile
        or (data and (data["account"] != account or data["profile"] != profile))
    ):
        raise OwnerMismatch
    return data or {"format": 1, "account": account, "profile": profile, "sections": {}}


def _summary(item: dict) -> dict:
    return {
        "synced_at": item.get("synced_at"),
        "last_attempt_at": item.get("attempted_at"),
        "last_attempt": item.get("attempt", "never"),
        "rows_in_last_sync": item.get("current", 0),
        "stored_rows": len(item.get("rows", [])),
        "pages": item.get("pages", 0),
        "limited": item.get("limited", False),
        "skipped_rows": item.get("skipped", 0),
    }


def status() -> dict:
    if not archive.configured():
        return {"status": "archive_disabled"}
    data = _read()
    items = data["sections"] if data else {}
    return {
        "status": "ready" if any(i.get("synced_at") for i in items.values()) else "empty",
        "source": "encrypted_archive",
        "sections": {s: _summary(items.get(s, {})) for s in collector.SECTIONS},
        "coverage": _WARNING,
    }


def note_failure(data: dict, section: str, reason: str) -> dict:
    """Keep old observations and timestamp. Store only fixed error codes."""
    item = data["sections"].setdefault(section, {})
    item.update(attempted_at=_now(), attempt=reason)
    archive.save(data)
    return {"status": reason, "section": section, **_summary(item)}


def _row_key(row: dict):
    return tuple(sorted((k, v) for k, v in row.items() if k != "last_seen_at"))


def store(data: dict, section: str, result: dict) -> dict:
    now = _now()
    skipped = result.get("skipped_rows", 0)
    if section == "labs":
        rows, invalid = normalized_results(result["rows"])
        skipped += invalid
    else:
        rows = [
            {"text": re.sub(r"(?<!\d)\d{8,}(?!\d)", "[redacted]", text)}
            for text in result["rows"]
            if text.strip()
        ]
    if not rows and not (section == "appointments" and result.get("appointments") == []):
        return note_failure(data, section, "unreadable")
    # Newest screen first. A disappearing or modified row is history, never
    # evidence that a prescription, referral or appointment is still active.
    previous = data["sections"].get(section, {})
    fresh = {_row_key(r): {**r, "last_seen_at": now} for r in rows}
    prior = [r for r in previous.get("rows", []) if _row_key(r) not in fresh]
    limited = bool(result["truncated"] or skipped)
    item = {
        "attempt": "limited" if limited else "ok",
        "attempted_at": now,
        "synced_at": now,
        "pages": result["pages"],
        "limited": limited,
        "skipped": skipped,
        "current": len(fresh),
        "rows": list(fresh.values()) + prior,
    }
    if section == "appointments" and "appointments" in result:
        item["appointments"] = [
            {key: row[key] for key in ("date", "time", "details")} for row in result["appointments"]
        ]
    data["sections"][section] = item
    archive.save(data)
    return {"status": item["attempt"], "section": section, **_summary(item)}


def _records(item, section, contains="", limit=10, offset=0, history=False):
    if not 1 <= limit <= 30 or len(contains) > 100 or offset < 0 or type(history) is not bool:
        return {"status": "invalid_filter"}
    rows = item["rows"] if history else item["rows"][: item["current"]]
    matches = [r for r in rows if contains.casefold() in r["text"].casefold()]
    page = matches[offset : offset + limit]
    more = offset + limit < len(matches)
    return {
        "status": "ok" if page else "no_match",
        "scope": "past and latest observations" if history else "last successful sync only",
        "rows": [r["text"][:1800] for r in page],
        "last_seen_at": [r["last_seen_at"] for r in page],
        "truncated": more or any(len(r["text"]) > 1800 for r in page),
        "next_offset": offset + limit if more else None,
    }


def query(op: str, params: dict) -> dict:
    """An offline query never opens a browser, contacts the site or touches a login."""
    if not archive.configured():
        return {"status": "archive_disabled"}
    section = params.get("section") if op == "record" else op
    if section not in collector.SECTIONS or (op == "record" and section == "labs"):
        return {"status": "unsupported_section"}
    data = _read()
    item = data["sections"].get(section, {}) if data else {}
    meta = {
        "source": "encrypted_archive",
        "section": section,
        "snapshot": _summary(item),
        "coverage": _WARNING,
    }
    if not item.get("synced_at"):
        return {
            "status": "not_synced",
            "instruction": "No readable saved data here. Request a sync with owner sign-in.",
            **meta,
        }
    try:
        if op == "labs" and not params.keys() - _LAB_ARGS:
            result = search_labs(stored=item["rows"], **params)
        elif op == "record":
            result = _records(item, **params)
        elif op == "appointments" and not params:
            if "appointments" not in item:
                result = {
                    "status": "unstructured",
                    "instruction": "Use read_record for appointments.",
                }
            else:
                result = {
                    "status": "ok",
                    "appointments": item["appointments"][:20],
                    "truncated": len(item["appointments"]) > 20 or item["limited"],
                    "scope": "Appointments as of sync. May have passed, changed or been cancelled.",
                }
        else:
            return {"status": "invalid_input"}
    except (TypeError, ValueError, AttributeError):
        return {"status": "invalid_input"}
    return {**result, **meta}
