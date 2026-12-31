import json
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from maccabi_mcp import laboratories
from maccabi_mcp.laboratories import (
    _parse_cards,
    _parse_detail,
    _search,
    laboratory_details,
    search_laboratories,
)

PROFILE_PATH = "/heb/labsandtherapists/labsandtherapistssearchresults/labsandtherapistsinfopage/"
KEY = "AB12" * 8


class FakePage:
    def __init__(self, cities):
        self.urls = []
        state = {"settings": {"labsandtherapists": {"Data": {"Cities": cities}}}}
        self.form = f"<script>window.__INITIAL_STATE__ = {json.dumps(state)};</script>"

    async def goto(self, url, **kwargs):
        self.url = url
        self.urls.append(url)
        return Mock(status=200)

    def locator(self, selector):
        return Mock(first=Mock(wait_for=AsyncMock()))

    async def content(self):
        if self.url == self.urls[0]:
            return self.form
        return "<h2>נמצאו 11 מעבדות</h2>" + card()


async def test_search_uses_only_public_codes_and_respects_total_count(monkeypatch):
    monkeypatch.setattr(laboratories, "_cities", (0, []))
    page = FakePage([{"K": "1234", "V": "חיפה"}])
    for number in (1, 2):
        result = await _search(page, "חיפה", number)
        assert result["status"] == "ok"
        assert result["laboratories"][0]["branch_key"] == KEY
        assert result["next_page"] is (number == 1)
        assert result["page_number"] == number
        assert result["source"] == page.url
        url = urlsplit(page.url)
        assert url.hostname == "serguide.maccabi4u.co.il"
        assert url.path == "/heb/labsandtherapists/labsandtherapistssearchresults/"
        assert parse_qs(url.query) == {
            "Field": ["168"],
            "City": ["1234"],
            "PageNumber": [str(number)],
        }
    assert len(page.urls) == 3


async def test_ambiguous_city_stops_before_requesting_results(monkeypatch):
    monkeypatch.setattr(laboratories, "_cities", (0, []))
    page = FakePage([{"K": "1234", "V": "קרית ים"}, {"K": "5678", "V": "קרית גת"}])
    result = await _search(page, "קרית", 1)
    assert result["status"] == "refine_search"
    assert set(result["suggestions"]) == {"קרית ים", "קרית גת"}
    assert len(page.urls) == 1


def card(service="שירותי מעבדה", path=PROFILE_PATH, key=KEY):
    href = f"{path}?ItemKeyIndex={key}&amp;RequestId=discard-this"
    return f"""
        <div class="docResualtWrap">
          <a class="docPropTitle" href="{href}">מכבי סניף לדוגמה</a>
          <div class="docPropSubTitle">{service}</div>
          <div class="sectionDoc">
            <div class="t_G_1_BF disNoneMobile">כתובת</div>
            <div class="t_G_1">רחוב דוגמה 9, חיפה</div>
          </div>
          <div class="contactDetailsWrap">
            <div class="contactDetailsTxt">טלפון:</div>
            <div class="contactDetailsAns">04-0000000</div>
          </div>
        </div>
    """


@pytest.mark.parametrize("service", ["שירותי מעבדה", "שרותי מעבדה"])
def test_search_results_keep_only_public_lab_fields(service):
    result = _parse_cards(card(service))
    assert result["status"] == "ok"
    assert result["next_page"] is False
    (branch,) = result["laboratories"]
    assert branch["name"] == "מכבי סניף לדוגמה"
    assert branch["address"] == "רחוב דוגמה 9, חיפה"
    assert branch["branch_key"] == KEY
    assert branch["phone"] == "04-0000000"
    assert "RequestId" not in str(result)
    assert "discard-this" not in str(result)


def test_directory_pagination_and_explicit_empty_state():
    more = '<a href="?PageNumber=2">הבא</a>'
    assert _parse_cards(card() + more)["next_page"] is True
    disabled = '<a href="?PageNumber=2" aria-disabled="true">הבא</a>'
    assert _parse_cards(card() + disabled)["next_page"] is False
    empty = _parse_cards("<h2>לא נמצאו מעבדות</h2>")
    assert empty["status"] == "no_matches"
    assert empty["laboratories"] == []
    assert empty["next_page"] is False


@pytest.mark.parametrize(
    "html",
    [
        card(service="פיזיותרפיה"),
        card(path=f"https://example.org{PROFILE_PATH}"),
        card(path=f"//example.org{PROFILE_PATH}"),
        card(path="/heb/doctors/doctorssearchresults/doctorsinfopage/"),
        card(key="invalid"),
        card(key=f"{KEY}&amp;ItemKeyIndex={'F' * 32}"),
        "<p>Verifying your browser</p>",
    ],
)
def test_unrecognized_or_untrusted_results_are_not_empty_searches(html):
    with pytest.raises(ValueError):
        _parse_cards(html)


def detail(service="שירותי מעבדה", department=168, *, include_catalog=True):
    info = {
        "Service_Name": "מכבי סניף לדוגמה",
        "ProfAreas": [department],
        "Full_Adress": "רחוב דוגמה 9, חיפה",
        "Treatments": [
            {"Sg_Treat_Name": "בדיקת דוגמה", "Remark_Text": ["בתיאום מראש"]},
        ],
    }
    if not include_catalog:
        info.pop("Treatments")
    previous = {"ItemKeyIndex": KEY}
    state = json.dumps({"info": {"infoResults": info, "infoResultsPreviousParams": previous}})
    return f"""
        <h2>{service}</h2>
        <div class="ActivityTimeColWrap" role="row">
          <div class="ActivityTimeCol" role="cell">א'</div>
          <div class="ActivityTimeCol" role="cell">07:15</div>
          <div class="ActivityTimeCol" role="cell">11:45</div>
          <div class="ActivityTimeCol" role="cell">שבועית</div>
          <div class="ActivityTimeCol" role="cell"></div>
        </div>
        <script>window.__INITIAL_STATE__ = {state};</script>
    """


def test_details_include_lab_hours_and_test_specific_instructions():
    result = _parse_detail(detail(), KEY)
    assert result["status"] == "ok"
    assert "07:15" in str(result["hours"])
    assert "11:45" in str(result["hours"])
    assert "בדיקת דוגמה" in str(result["catalog"])
    assert "בתיאום מראש" in str(result["catalog"])


def test_missing_catalog_is_partial():
    result = _parse_detail(detail(include_catalog=False))
    assert result["status"] == "partial"
    assert result["catalog"] == []
    assert "07:15" in str(result["hours"])


def test_mismatched_branch_key_rejected():
    with pytest.raises(ValueError):
        _parse_detail(detail(), "F" * 32)


@pytest.mark.parametrize("html", [detail(service="פיזיותרפיה"), detail(department=21)])
def test_details_require_matching_service_and_department(html):
    with pytest.raises(ValueError):
        _parse_detail(html)


@pytest.mark.parametrize(
    "params",
    [
        {"city": ""},
        {"city": "חיפה 123"},
        {"city": "https://example.org"},
        {"city": "חיפה", "page_number": 0},
        {"city": "חיפה", "page_number": 11},
    ],
)
async def test_invalid_lab_search(params):
    assert (await search_laboratories(**params))["status"] == "invalid_query"


@pytest.mark.parametrize("key", ["A" * 31, "F" * 257, "G" * 32, KEY + "&RequestId=discard-this"])
async def test_invalid_branch_key(key):
    assert (await laboratory_details(key))["status"] == "invalid_query"
