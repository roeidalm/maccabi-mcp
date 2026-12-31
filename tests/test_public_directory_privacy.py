"""Public search selection and listing provenance, entirely offline."""

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from maccabi_mcp import directory, laboratories

KEY = "ABcd0123" * 6
OTHER = "abcd" * 12


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    def forbidden():
        pytest.fail("unexpected live browser")

    monkeypatch.setattr(directory, "async_playwright", forbidden)
    monkeypatch.setattr(laboratories, "async_playwright", forbidden)
    monkeypatch.setattr(directory, "_recent", (0, ()))
    monkeypatch.setattr(laboratories, "_issued", {})
    monkeypatch.setattr(laboratories, "_cities", (0, []))
    monkeypatch.setattr(laboratories, "_CATALOG", tmp_path)
    monkeypatch.setattr(laboratories, "_catalog_owners", lambda: {os.getuid()})


class DoctorPage:
    def __init__(self, field="888", city="777"):
        choices = {
            "Cities": [{"K": city, "V": "עיר בדויה"}],
            "Fields": [{"K": field, "V": "עור ומין"}],
        }
        self.urls = []
        state = {"settings": {"doctors": {"Data": choices}}}
        self.initial = "window.__INITIAL_STATE__ = " + json.dumps(state)

    async def goto(self, url, **kwargs):
        self.url = url
        self.urls.append(url)
        return SimpleNamespace(status=200)

    def locator(self, selector):
        script = SimpleNamespace(
            text_content=AsyncMock(return_value=self.initial), wait_for=AsyncMock()
        )
        return SimpleNamespace(first=script)

    async def content(self):
        return """
            <div class="docResualtWrap"><div class="docPropTitle">ד״ר שם אחר</div></div>
            <div class="docResualtWrap"><div class="docPropTitle">ד״ר דוגמה בדויה</div></div>
        """


async def test_name_filtering_happens_before_limit_and_only_on_local_rows():
    page = DoctorPage()
    result = await directory._search(page, "בדויה דוגמה", "עור", "עיר בדויה", 1)
    assert [doc["name"] for doc in result["doctors"]] == ["ד״ר דוגמה בדויה"]
    assert page.urls == [directory._FORM, directory._RESULTS + "?PageNumber=1&City=777&Field=888"]
    assert (await directory.search_doctors(name="ד״ר דוגמה"))["doctors"] == result["doctors"]
    assert (await directory.search_doctors(name="דוג"))["status"] == "refine_search"


@pytest.mark.parametrize(
    "value", ["מידע רפואי אישי", "password hunter", "Bearer testtoken", "private&other=test", "סוד"]
)
async def test_arbitrary_doctor_text_cannot_reach_the_browser_or_get_echoed(value):
    # Name only must not even open a browser. Adding a valid city still sends no name.
    assert (await directory.search_doctors(name=value))["status"] in (
        "refine_search",
        "invalid_query",
    )
    page = DoctorPage()
    result = await directory._search(page, value, "", "עיר בדויה", 1)
    assert result["status"] == "refine_search"
    assert value not in str(result)
    assert parse_qs(urlsplit(page.urls[-1]).query) == {"PageNumber": ["1"], "City": ["777"]}


@pytest.mark.parametrize("field", ["101&DocName=test", "123x", "123456789", "１２３", ""])
async def test_remote_dropdown_codes_must_be_numeric(field):
    page = DoctorPage(field=field)
    result = await directory._search(page, "", "עור", "עיר בדויה", 1)
    assert result["status"] == "refine_search"
    assert page.urls == [directory._FORM]


async def test_partial_specialty_can_only_be_suggested():
    page = DoctorPage()
    result = await directory._search(page, "", "עור ומ", "", 1)
    assert result["status"] == "refine_search"
    assert result["suggestions"] == ["עור ומין"]
    assert page.urls == [directory._FORM]


async def test_name_only_does_not_use_an_expired_result(monkeypatch):
    await directory._search(DoctorPage(), "", "עור ומין", "", 1)
    expiry, _ = directory._recent
    monkeypatch.setattr(directory, "monotonic", lambda: expiry)
    assert (await directory.search_doctors(name="דוגמה"))["status"] == "refine_search"


def cached_listing(tmp_path, page=2, **changes):
    row = {
        "status": "ok",
        "source": laboratories._RESULTS + f"?Field=168&City=777&PageNumber={page}",
        "page_number": page,
        "laboratories": [{"name": "מעבדת דוגמה", "branch_key": KEY}],
        "next_page": False,
        **changes,
    }
    path = tmp_path / f"pages-{page}.json"
    path.write_text(json.dumps(row))
    path.chmod(0o644)
    return path


async def test_only_canonical_key_from_verified_search_results_is_sent(monkeypatch):
    html = f"""
    <div class="docResualtWrap">
      <div class="docPropSubTitle">שירותי מעבדה</div>
      <a class="docPropTitle" href="{urlsplit(laboratories._INFO).path}?ItemKeyIndex={KEY}">דוגמה</a>
    </div>
    """
    monkeypatch.setattr(laboratories, "_cities", (float("inf"), [{"V": "חיפה", "K": 123}]))
    visit = AsyncMock(return_value=html)
    monkeypatch.setattr(laboratories, "_visit", visit)
    # Parsing a document alone does not register the branch.
    laboratories._parse_cards(html)
    assert (await laboratories.laboratory_details(KEY))["status"] == "invalid_query"
    assert (await laboratories._search(None, "חיפה", 1))["status"] == "ok"
    assert visit.await_args.args[1] == laboratories._RESULTS + "?Field=168&City=123&PageNumber=1"
    lookup = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(laboratories, "_lookup", lookup)
    assert (await laboratories.laboratory_details(KEY.lower()))["status"] == "ok"
    lookup.assert_awaited_once_with(key=KEY)
    monkeypatch.setattr(laboratories, "monotonic", lambda: float("inf"))
    assert (await laboratories.laboratory_details(KEY))["status"] == "invalid_query"
    assert lookup.await_count == 1


async def test_new_client_accepts_only_known_keys_from_shared_pages(monkeypatch, tmp_path):
    path = cached_listing(tmp_path)
    before = path.stat()
    lookup = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(laboratories, "_lookup", lookup)
    assert (await laboratories.laboratory_details(OTHER))["status"] == "invalid_query"
    assert (await laboratories.laboratory_details(KEY.upper()))["status"] == "ok"
    lookup.assert_awaited_once_with(key=KEY)
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    path.unlink()
    assert (await laboratories.laboratory_details(KEY))["status"] == "invalid_query"


@pytest.mark.parametrize(
    "bad",
    [
        "expired",
        "future",
        "symlink",
        "writable",
        "writable-parent",
        "owner",
        "invalid-json",
        "invalid-key",
        "source",
        "source-field",
        "status",
        "detail-only",
        "wrong-page",
        "arbitrary-key",
    ],
)
async def test_untrusted_listing_never_opens_browser(monkeypatch, tmp_path, bad):
    path = cached_listing(tmp_path)
    if bad == "expired":
        os.utime(path, (laboratories.time() - 86410,) * 2)
    elif bad == "future":
        os.utime(path, (laboratories.time() + 600,) * 2)
    elif bad == "symlink":
        path.symlink_to(path.rename(tmp_path / "elsewhere"))
    elif bad == "writable":
        path.chmod(0o666)
    elif bad == "writable-parent":
        tmp_path.chmod(0o777)
    elif bad == "owner":
        monkeypatch.setattr(laboratories, "_catalog_owners", lambda: set())
    elif bad == "invalid-json":
        path.write_text("malformed")
    elif bad == "invalid-key":
        cached_listing(tmp_path, laboratories=[{"branch_key": KEY}, {"branch_key": "unknown"}])
    elif bad == "source":
        cached_listing(tmp_path, source="https://example.test/?Field=168&City=777&PageNumber=2")
    elif bad == "source-field":
        cached_listing(tmp_path, source=laboratories._RESULTS + "?Field=123&City=777&PageNumber=2")
    elif bad == "status":
        cached_listing(tmp_path, status="unavailable")
    elif bad == "detail-only":
        path.rename(tmp_path / f"branch-{KEY.lower()}.json")
    elif bad == "wrong-page":
        path.rename(tmp_path / "pages-1.json")
    elif bad == "arbitrary-key":
        cached_listing(tmp_path, laboratories=[{"branch_key": OTHER}])
    assert (await laboratories.laboratory_details(KEY))["status"] == "invalid_query"


@pytest.mark.parametrize("public_only", [True, False])
async def test_mcp_clients_enforce_provenance_before_lookup(monkeypatch, tmp_path, public_only):
    from maccabi_mcp.server import create_server

    cached_listing(tmp_path)
    lookup = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(laboratories, "_lookup", lookup)
    client = create_server(public_only=public_only)
    _, result = await client.call_tool("laboratory_details", {"branch_key": OTHER})
    assert result["status"] == "invalid_query"
    lookup.assert_not_awaited()
    _, result = await client.call_tool("laboratory_details", {"branch_key": KEY.lower()})
    assert result["status"] == "ok"
    lookup.assert_awaited_once_with(key=KEY)
    _, result = await client.call_tool("search_doctors", {"name": "פרטים אישיים"})
    assert result["status"] == "refine_search"
