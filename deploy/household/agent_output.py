"""Small, tool-specific evidence projections for authenticated single-member gateways."""

import re

_PUBLIC = {"search_doctors", "search_laboratories", "laboratory_details"}
_SECTIONS = {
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
}
_META = (
    "status source section scope coverage warning instruction reason limited truncated "
    "offset next_offset next_page page_number empty_scope skipped_rows"
)
_FRESHNESS = "status synced_at last_attempt last_attempt_at limited skipped_rows empty_scope"
_VISIT = "doctor date time visit_type details specialty clinic"
_ACTION = "action review_id expires_within_seconds " + _VISIT
_EMAIL = re.compile(r"[^\s@|:]+@[^\s@|:]+")
_NUMBER = re.compile(r"(?<!\d)(?:(?:\+?972[- .]?|0)[2-9]\d?[- .]?\d{3}[- .]?\d{4}|\d{8,})(?!\d)")
_LABEL = re.compile(
    r"(?i)(?:שם (?:המטופל[ת]?|החבר[ה]?|פרטי|משפחה)|תאריך לידה|כתובת מגורים|"
    r"patient(?: name)?|member name|date of birth|home address|dob)"
    r"\s*[:=]\s*[^|;\n,]+"
)
_ID = re.compile(r"(?i)(?:ת[.״׳']?ז|תעודת זהות|מזהה|patient id|member id|\bid)\s*[:=]\s*[\w-]+")


def _pick(row, fields):
    if not isinstance(row, dict):
        return {}
    return {
        k: row[k]
        for k in fields.split()
        if k in row and (row[k] is None or type(row[k]) in (bool, int, float, str))
    }


def _clean(text, profile):
    if not isinstance(text, str):
        return ""
    text = re.sub(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", text)
    if isinstance(profile, str) and len(profile.strip()) >= 3:
        text = text.replace(profile.strip(), "[redacted]")
    for pattern in (_LABEL, _ID, _EMAIL, _NUMBER):
        text = pattern.sub("[redacted]", text)
    return text


def minimize(name: str, args: dict, result: dict) -> dict:
    if not isinstance(result, dict) or not isinstance(args, dict):
        return {"status": "unavailable"}
    if name in _PUBLIC:
        return result

    out = _pick(result, _META)
    if out.get("status") == "login_required":
        out["instruction"] = "Sign in once and verify your profile in the private owner console."
    if "snapshot" in result:
        out["snapshot"] = _pick(result["snapshot"], _FRESHNESS)

    def items(key):
        return result[key] if isinstance(result.get(key), list) else []

    def clean(value):
        return _clean(value, result.get("profile"))

    def visit(row, fields=_VISIT):
        entry = _pick(row, fields)
        if "details" in entry:
            entry["details"] = clean(entry["details"])
        return entry

    if name == "session_status":
        out.update(_pick(result, "pending local_idle_seconds_remaining"))
    elif name in {"archive_status", "sync_records"}:
        out.update(_pick(result, "updated stopped_at"))
        if isinstance(result.get("sections"), dict):
            out["sections"] = {
                k: _pick(v, _FRESHNESS) for k, v in result["sections"].items() if k in _SECTIONS
            }
        if "remaining" in result:
            out["remaining"] = [
                s for s in items("remaining") if isinstance(s, str) and s in _SECTIONS
            ]
    elif name == "review_referrals" and "referrals" in result:
        out["referrals"] = []
        for row in items("referrals"):
            if not isinstance(row, dict):
                continue
            referral = _pick(row, "status valid_from valid_until saved_at")
            # All three arrays come from the daemon's already-sanitized PDF parser.
            # Preserve every line, its order, and all preparation and uncertainty evidence.
            for field in ("issues", "tests", "instructions"):
                if isinstance(row.get(field), list):
                    referral[field] = [s for s in row[field] if isinstance(s, str)]
            out["referrals"].append(referral)
    elif name == "list_documents" and "documents" in result:
        out["documents"] = [
            _pick(row, "document_id section date saved_at size") for row in items("documents")
        ]
    elif name == "read_document_chunk":
        # Only the daemon can approve and consume a grant for the requested ID.
        if out.get("status") == "ok":
            if (
                not args.get("document_id")
                or result.get("offset") != args.get("offset", 0)
                or not isinstance(result.get("base64"), str)
            ):
                return {"status": "unavailable"}
            out.update(_pick(result, "base64 total_bytes"))
    elif name == "find_lab_results":
        out.update(_pick(result, "count multiple_on_latest_day"))
        fields = "name date source last_seen_at"
        if args.get("include_values") is True:
            fields += " value unit reference_range"
        if "matches" in result:
            out["matches"] = [_pick(row, fields) for row in items("matches")]
        if "latest" in result:
            out["latest"] = _pick(result["latest"], fields) if result["latest"] else None
    elif name == "read_record":
        if "rows" in result:
            out["rows"] = [
                clean(row) if isinstance(row, str) else clean(_pick(row, "text").get("text"))
                for row in items("rows")
            ]
        if "last_seen_at" in result:
            out["last_seen_at"] = [v if isinstance(v, str) else None for v in items("last_seen_at")]
    elif name in {"list_appointments", "list_slots", "list_clinic_slots"}:
        out.update(visit(result))
        for key in ("slots", "appointments"):
            if key in result:
                out[key] = [visit(row) for row in items(key)]
        if "times" in result:
            out["times"] = [s for s in items("times") if isinstance(s, str)]
    elif name in {"prepare_booking", "prepare_cancellation", "prepare_message", "action_status"}:
        out.update(visit(result, _ACTION))
        if "preview" in result:
            out["preview"] = visit(result["preview"], _ACTION)
    elif name == "remember_medical_context":
        out.update(_pick(result, "updated_at replaced"))
    elif name == "recall_medical_context" and "items" in result:
        topic = str(args.get("topic") or "").strip().casefold()
        notes = [
            _pick(row, "topic summary updated_at")
            for row in items("items")
            if isinstance(row, dict)
            and isinstance(row.get("topic"), str)
            and (not topic or row["topic"].casefold() == topic)
        ]
        notes.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
        out["items"] = notes[:1]
        if len(notes) > 1:
            out["truncated"] = True
    return out
