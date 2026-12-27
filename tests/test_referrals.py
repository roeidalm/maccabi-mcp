"""Synthetic referral text and PDF data only."""

import shutil
import subprocess

import pytest

from maccabi_mcp import archive, documents, referrals

_HEADER = "שם המטופל: Hidden Person\nתאריך לידה: 03/02/1980\nמזהה: 000000000\n"
_TESTS = "\u202bהבדיקות המבוקשות\u202c\nExample Test - 01234   Example 2 - 02345\n"
_NOTE = "צום לפני הבדיקה :לביצוע הבדיקות בהפנייה זו יש לקרוא את ההערות"
_VALIDITY = "תוקף ההמלצה ל 180יום ,מתאריך 01/01/2020עד תאריך .29/06/2020"
_TEXT = _HEADER + _TESTS + _NOTE + "\n• שורה אחת\nוהמשך השורה\n" + _VALIDITY + "\nHidden footer\f"


@pytest.fixture
def indexed(monkeypatch):
    monkeypatch.setattr(archive, "configured", lambda: True)
    index = {
        key * 64: {
            "section": "referrals" if key != "c" else "visits",
            "saved_at": f"2025-01-0{day}T10:00:00Z",
            "date": None,
            "name": "Hidden Member",
        }
        for key, day in zip("abcd", [2, 1, 4, 3], strict=True)
    }
    monkeypatch.setattr(documents, "_index", lambda: index)
    read = []

    def load(key):
        read.append(key)
        return key.encode()

    monkeypatch.setattr(documents, "load_pdf", load)
    monkeypatch.setattr(referrals, "_extract", lambda _: _TEXT)
    return read


def test_newest_saved_referrals_only_including_expired(indexed):
    page = referrals.review_referrals(limit=1)
    assert page["status"] == "ok" and page["next_offset"] == 1
    assert indexed == ["d" * 64]
    assert page["referrals"] == [
        {
            "document_id": "d" * 64,
            "saved_at": "2025-01-03T10:00:00Z",
            "status": "ok",
            "valid_from": "2020-01-01",
            "valid_until": "2020-06-29",
            "tests": ["Example Test", "Example 2"],
            "instructions": [_NOTE, "• שורה אחת", "והמשך השורה"],
            "issues": [],
        }
    ]
    assert "Hidden" not in str(page)
    page = referrals.review_referrals(offset=page["next_offset"])
    assert page["next_offset"] is None
    assert indexed == ["d" * 64, "a" * 64, "b" * 64]
    assert referrals.review_referrals(offset=3)["status"] == "empty"


@pytest.mark.parametrize(
    "args", [{"offset": -1}, {"offset": True}, {"limit": False}, {"limit": 5}, {"limit": 0}]
)
def test_bounds(indexed, args):
    assert referrals.review_referrals(**args) == {"status": "invalid_input"}
    assert not indexed


def test_disabled(monkeypatch):
    monkeypatch.setattr(archive, "configured", lambda: False)
    assert referrals.review_referrals() == {"status": "archive_disabled"}


def test_multipage_does_not_expose_headers_or_embedded_identifiers():
    extra = "הנחיות מיוחדות\n• טקסט נוסף\nשורת המשך"
    fields = [
        "טלפון 00-0000000",
        "example@sample.test",
        "https://sample.test",
        "000-000-000",
        "חתימת הרופא",
        "שם פרטי: Hidden Person",
        "תאריך לידה 03.02.1980",
    ]
    text = _TEXT + _HEADER + extra + "\n" + "\n".join(fields) + "\n" + _VALIDITY
    result = referrals._parse(text)
    assert result["instructions"][-3:] == extra.splitlines()
    assert result["issues"] == ["withheld_line"]
    for secret in ["Hidden", "1980", *fields]:
        assert secret not in str(result)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\f",
        "Hidden Person\f",
        _HEADER + _NOTE,
        _TESTS,
        _TEXT + "\f",
        _TEXT.replace("01/01/2020", "31/02/2020"),
        _TEXT + _VALIDITY.replace("2020", "2019"),
    ],
)
def test_unrecognized_or_conflicting_data_is_partial(indexed, monkeypatch, text):
    monkeypatch.setattr(referrals, "_extract", lambda _: text)
    result = referrals.review_referrals(limit=1)
    (item,) = result["referrals"]
    assert result["status"] == item["status"] == "partial"
    assert item["issues"] and "Hidden" not in str(result)
    if text != _TEXT + "\f":
        assert item["valid_from"] is item["valid_until"] is None


@pytest.mark.parametrize(
    ("error", "issue"),
    [
        (archive.ArchiveError, "document_unavailable"),
        (FileNotFoundError, "extractor_unavailable"),
        (ValueError, "unreadable"),
        (TimeoutError, "timeout"),
        (OverflowError, "too_large"),
    ],
)
def test_one_failure_does_not_hide_other_items(indexed, monkeypatch, error, issue, capsys):
    def extract(payload):
        if payload.startswith(b"d"):
            raise error("/Hidden path")
        return _TEXT

    monkeypatch.setattr(referrals, "_extract", extract)
    page = referrals.review_referrals()
    first, *rest = page["referrals"]
    assert first["issues"] == [issue]
    assert page["status"] == first["status"] == "partial"
    assert all(row["status"] == "ok" for row in rest)
    assert "Hidden" not in str(page) and capsys.readouterr() == ("", "")


def test_input_size_checked_before_extraction(indexed, monkeypatch):
    monkeypatch.setattr(referrals, "_MAX_PDF", 8)
    assert referrals.review_referrals()["referrals"][0]["issues"] == ["too_large"]


def _pdf():
    stream = b"BT /F1 12 Tf 40 700 Td (Synthetic marker) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>"
        ),
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    data = b"%PDF-1.7\n"
    table = b"xref\n0 6\n0000000000 65535 f \n"
    for number, obj in enumerate(objects, 1):
        table += f"{len(data):010d} 00000 n \n".encode()
        data += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    return (
        data
        + table
        + f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{len(data)}\n%%EOF\n".encode()
    )


@pytest.mark.skipif(not shutil.which("pdftotext"), reason="optional local extractor")
def test_local_extractor_pipes_limits_and_diagnostics(monkeypatch, capsys):
    payload = _pdf()
    assert "Synthetic marker" in referrals._extract(payload)
    with pytest.raises((ValueError, OSError)):
        referrals._extract(b"Hidden invalid input")
    assert capsys.readouterr() == ("", "")
    monkeypatch.setattr(referrals, "_MAX_TEXT", 2)
    with pytest.raises(OverflowError):
        referrals._extract(payload)
    monkeypatch.setattr(referrals, "_TIMEOUT", 0)
    with pytest.raises((TimeoutError, subprocess.TimeoutExpired)):
        referrals._extract(payload)


def test_repeated_header_and_continuation_without_new_heading():
    page = _HEADER + "• יש לקרוא הערה נוספת\nשורת המשך\n" + _VALIDITY
    result = referrals._parse(_TEXT + page)
    assert result["instructions"][-2:] == ["• יש לקרוא הערה נוספת", "שורת המשך"]
    assert result["issues"] == []
    assert "Hidden" not in str(result)


def test_unknown_rows_and_empty_guidance_cannot_look_complete():
    text = _TESTS + "Another Test - 01234  Hidden Name\nהנחיות:\n" + _VALIDITY
    result = referrals._parse(text)
    assert "Hidden" not in str(result)
    assert result["issues"] == ["missing_instructions", "unrecognized_row"]


def test_special_notices_after_validity():
    extra = ["שימו לב", "הערה נוספת", "הודעה", "יש לקרוא גם את ההמשך", "בדיקות ערב"]
    text = _TEXT.rstrip("\f") + "\n" + "\n".join(extra) + "\nחתימת הרופא\nHidden doctor"
    result = referrals._parse(text)
    assert result["instructions"][-len(extra) :] == extra
    assert not result["issues"] and "Hidden" not in str(result)


def test_test_list_intro_and_guidance_on_both_sides_of_validity():
    lines = [
        "דף מידע לבדיקות",
        "הפניה מכבי מעבדה בדיקות",
        "להלן הבדיקות נא לעיין בהנחיות",
        "Example A - 01234    Example B - 02345",
        "נא לעיין בהסבר",
        _NOTE,
        "לעיתים תתבצענה בדיקות נוספות " + _VALIDITY,
        "לביצוע הבדיקות נא לעיין בעמוד הבא",
        "שעות מעבדה",
        "יש קוד",
        "שורה",
        "שעות שירותי מעבדה",
        "דף1 מתוך 1",
        "Hidden footer",
    ]
    result = referrals._parse(_HEADER + "\n".join(lines))
    assert result["tests"] == ["Example A", "Example B"]
    assert result["instructions"] == [*lines[4:6], "לעיתים תתבצענה בדיקות נוספות", *lines[7:12]]
    assert not result["issues"]


def test_excessive_short_lines_do_not_overflow_ipc(indexed, monkeypatch):
    monkeypatch.setattr(referrals, "_extract", lambda _: _TEXT + '"\n' * 11000)
    page = referrals.review_referrals()
    assert page["status"] == "partial"
    assert all(item["issues"] == ["too_large"] for item in page["referrals"])


def test_identification_directions_and_notices_without_actual_ids_or_contact_details():
    first = "יש להביא תעודת זהות לצורך ביצוע."
    second = "לציין מספר זהות על כל אחד מ-3 הטפסים"
    phone = "יש לפנות בטלפון *1234 למידע"
    link = "אנא קראו על הבדיקות ניתן לעיין בכתובת www.example.test/example"
    tail = ["שעות מעבדה", "יש קוד", "המשך", "שעות שירותי מעבדה"]
    text = "\n".join([_HEADER, _TESTS, _NOTE, first, second, phone, _VALIDITY, link, *tail, "דף1"])
    result = referrals._parse(text)
    assert not result["issues"]
    assert result["instructions"] == [
        _NOTE,
        first,
        second,
        phone.replace("*1234", "[מוקד]"),
        link.replace("www.example.test/example", "[קישור]"),
        *tail,
    ]
    for value in ["1234", "example.test", "Hidden", "1980"]:
        assert value not in str(result)


@pytest.mark.parametrize(
    "field",
    [
        "יש לציין תעודת זהות 000000000",
        "מספר זהות: שם המטופל Hidden",
        "יש לפנות בטלפון *1234 או בטלפון 00-0000000",
        "בכתובת www.example.test כתובת הבית Hidden",
    ],
)
def test_identifying_fields_are_withheld_even_in_directions(field):
    assert referrals._notice(field) is None


@pytest.mark.parametrize(
    "as_of", ["", "2020-02-30", "2020" + "0101", "2020-W01-3", "2020-01-01 ", 1, False]
)
def test_as_of_requires_calendar_date_before_access(indexed, as_of):
    assert referrals.review_referrals(as_of=as_of) == {"status": "invalid_input"}
    assert not indexed


@pytest.mark.parametrize("as_of", ["2020-01-01", "2020-02-29", "2020-06-29"])
def test_as_of_includes_both_endpoints(indexed, as_of):
    page = referrals.review_referrals(as_of=as_of)
    assert page["status"] == "ok"
    assert all(item["tests"] and item["instructions"] for item in page["referrals"])


@pytest.mark.parametrize("as_of", ["2019-12-31", "2020-06-30"])
def test_as_of_omits_only_outside_details_and_keeps_pagination(indexed, as_of):
    page = referrals.review_referrals(as_of=as_of, limit=1)
    assert page["status"] == "ok" and page["next_offset"] == 1
    assert as_of in page["coverage"]
    (item,) = page["referrals"]
    assert item["status"] == "outside_validity"
    assert item["valid_from"] == "2020-01-01" and item["valid_until"] == "2020-06-29"
    assert item["document_id"] == "d" * 64 and not item["tests"] and not item["instructions"]
    assert "Example" not in str(page) and _NOTE not in str(page)


def test_as_of_keeps_undated_and_uncertain_details(indexed, monkeypatch):
    def extract(payload):
        if payload.startswith(b"d"):
            return _TEXT.replace(_VALIDITY, "חתימת הרופא")
        if payload.startswith(b"a"):
            return _TEXT + _VALIDITY.replace("2020", "2021")
        return _TEXT

    monkeypatch.setattr(referrals, "_extract", extract)
    page = referrals.review_referrals(as_of="2024-03-14")
    assert page["status"] == "partial"
    undated, ambiguous, expired = page["referrals"]
    for row in [undated, ambiguous]:
        assert row["status"] == "partial" and row["tests"] and row["instructions"]
    assert expired["status"] == "outside_validity" and not expired["tests"]


@pytest.mark.parametrize("prefix", ["", "ל"])
def test_separated_validity_and_expiration_only(indexed, monkeypatch, prefix):
    def extract(payload):
        if payload.startswith(b"d"):
            return _TEXT.replace("עד תאריך", " -עד תאריך")
        if payload.startswith(b"a"):
            return _TEXT.replace(_VALIDITY, f"תוקף ההפניה עד {prefix}30/04/2020-")
        return _TEXT + "תוקף ההפניה עד 01/01/2030"

    monkeypatch.setattr(referrals, "_extract", extract)
    page = referrals.review_referrals(as_of="2020-05-01")
    first, expired, conflicting = page["referrals"]
    assert first["status"] == "ok" and first["valid_until"] == "2020-06-29"
    assert expired["status"] == "outside_validity" and not expired["tests"]
    assert expired["valid_from"] is None and expired["valid_until"] == "2020-04-30"
    assert conflicting["status"] == "partial" and conflicting["valid_until"] is None
    page = referrals.review_referrals(as_of="2020-04-01")
    assert page["referrals"][1]["issues"] == ["unknown_start"]
    assert page["referrals"][1]["instructions"]


def test_escaped_text_bound_preserves_page_cursor(indexed, monkeypatch):
    payload = _TEXT + _HEADER + "הנחיות\n" + ("א" + '"' * 990 + "\n") * 40
    monkeypatch.setattr(referrals, "_extract", lambda _: payload)
    page = referrals.review_referrals(limit=1)
    assert page["status"] == "partial" and page["next_offset"] == 1
    assert page["referrals"][0]["issues"] == ["too_large"]
