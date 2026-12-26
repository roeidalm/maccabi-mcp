import json
from urllib.parse import parse_qs, urlsplit

import pytest

from maccabi_mcp.directory import _choices, _parse_results, _resolve, search_doctors

PROFILE_PATH = "/heb/doctors/doctorssearchresults/doctorsinfopage/"
KEY = "AB" * 32


def card(name, clinic_date, remote_date, href=None):
    link = href or f"{PROFILE_PATH}?ItemKeyIndex={KEY}&amp;RequestId=private"
    return f"""
        <div class="docResualtWrap">
          <a class="docPropTitle" href="{link}">{name}</a>
          <div class="docPropSubTitle">ילדים</div>
          <div class="docResualtList"><ul><li>אין קבלת חברים חדשים</li></ul></div>
          <div class="sectionDoc">
            <div class="t_G_1_BF disNoneMobile">כתובת</div>
            <div class="t_G_1">רחוב דוגמה 9, חיפה</div>
          </div>
          <div class="contactDetailsWrap">
            <div class="contactDetailsTxt">טלפון:</div>
            <div class="contactDetailsAns">*0000</div>
          </div>
          <div class="orderButtonGap">
            <div><div class="contactDetailsTxt">במרפאה:</div>
              <div class="contactDetailsAns">יום א' {clinic_date}</div></div>
            <div><div class="contactDetailsTxt">מרחוק:</div>
              <div class="contactDetailsAns">יום ב' {remote_date}</div></div>
          </div>
          <div class="zimunButtons">זימון תור</div>
        </div>
    """


def test_earliest_visible_date_modes_and_public_links():
    html = card("ד״ר דוגמה", "02/03/31", "03/03/31") + card("ד״ר רופאה", "10/03/2031", "01/03/31")
    response = _parse_results(html, 1)
    assert response["status"] == "ok"
    (doc,) = response["doctors"]
    assert doc["name"] == "ד״ר רופאה"
    assert doc["notices"] == ["אין קבלת חברים חדשים"]
    assert doc["specialty"] == "ילדים"
    assert doc["phones"] == [{"type": "טלפון", "number": "*0000"}]
    assert [(s["visit_type"], s["date"]) for s in doc["next_appointments"]] == [
        ("במרפאה", "2031-03-10"),
        ("מרחוק", "2031-03-01"),
    ]
    assert "private" not in str(response)
    assert (
        doc["profile_url"] == f"https://serguide.maccabi4u.co.il{PROFILE_PATH}?ItemKeyIndex={KEY}"
    )
    assert doc["booking_button_shown"]
    assert doc["doctor_key"] == KEY
    assert parse_qs(urlsplit(doc["map_url"]).query)["query"] == ["רחוב דוגמה 9, חיפה"]
    assert parse_qs(urlsplit(doc["review_search_url"]).query)["q"] == ["ד״ר רופאה חוות דעת פורום"]


def test_invalid_date_and_untrusted_profile_do_not_produce_appointments_or_links():
    html = card(
        "ד״ר רופא", "31/02/31", "לברר", f"https://example.org{PROFILE_PATH}?ItemKeyIndex={KEY}"
    )
    doc = _parse_results(html, 1)["doctors"][0]
    assert doc["profile_url"] is None
    assert doc["doctor_key"] is None
    assert all(slot["date"] is None for slot in doc["next_appointments"])


def test_no_matches_requires_explicit_empty_heading():
    assert _parse_results("<h2>לא נמצאו רופאים</h2>", 10)["status"] == "no_matches"
    with pytest.raises(ValueError):
        _parse_results("<p>Verifying your browser</p>", 10)


def test_options_and_ambiguous_values():
    data = {
        "Cities": [{"V": "תל אביב - יפו", "K": "1234"}],
        "Fields": [
            {"V": "ילדים", "K": "001"},
            {"V": "ילדים - קרדיולוגיה", "K": "002"},
            {"V": "קרדיולוגיה", "K": "003"},
        ],
    }
    state = json.dumps({"settings": {"doctors": {"Data": data}}})
    options = _choices(f"window.__INITIAL_STATE__ = {state};")
    assert _resolve("תל אביב", options["City"]) == ("1234", [])
    assert _resolve("ילדים", options["Field"]) == ("001", [])
    assert _resolve("קרדיו", options["Field"]) == (None, ["ילדים - קרדיולוגיה", "קרדיולוגיה"])
    assert _resolve("חיפה", options["City"]) == (None, [])


@pytest.mark.parametrize(
    "params",
    [{}, {"name": "0" * 9}, {"city": "https://example.org"}, {"name": "כהן", "limit": 11}],
)
async def test_non_directory_inputs_rejected_before_opening_browser(params):
    assert (await search_doctors(**params))["status"] == "invalid_query"
