"""Synthetic, fully intercepted clinic availability screens."""

from time import monotonic
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import Error, async_playwright

from maccabi_mcp import archive, availability, directory, portal, records, reports

_KEY = "AB" * 32
_DOCTOR = "ד״ר בדיקה לדוגמה"
_PROFILE = directory._INFO + "?ItemKeyIndex=" + _KEY
_GATE = "https://mc.maccabi4u.co.il/example"
_CLINIC = portal.HOME + "fixture"
_LINK = f'<a class="showSearch" href="{_GATE}">זימון תור</a>'
_RADIOS = """
  <button aria-checked="false" onclick="this.ariaChecked='true'">ביקור רגיל</button>
  <button aria-checked="false" onclick="location.href='/wrong'">ביקור טלפוני</button>"""
_NEXT = """
  <button onclick="document.querySelector('main').hidden=true;
                   document.querySelector('section').hidden=false">
    המשך להצגת תורים פנויים</button>"""
_RESULT = """
  <section hidden>
    <p>ביקור רגיל</p>
    <div class="TimeSelect__pickTimeWrap">
      <p>למועד הקרוב ביותר</p>
      <p>תורים פנויים ליום ב׳ 01/01/35</p>
      <button disabled>08:00</button>
      <button aria-disabled="true">08:30</button>
      <button style="opacity:0">09:00</button>
      <button onclick="location.href='/wrong'">10:30</button>
      <button onclick="location.href='/wrong'">09:30</button>
      <button onclick="location.href='/wrong'">קביעת תור</button>
      <button>27:99</button>
    </div>
  </section>"""
_SCREEN = (
    '<h2 class="DoctorDetails__name">ד"ר לדוגמה בדיקה</h2>'
    + f"<main>{_RADIOS}{_NEXT}</main>"
    + _RESULT
)


@pytest.fixture
async def service(monkeypatch):
    monkeypatch.setattr(archive, "configured", lambda: True)
    monkeypatch.setattr(archive, "load", lambda: None)
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(chromium_sandbox=True)
        except Error as exc:
            if "Executable doesn't exist" not in str(exc):
                raise
            browser = await pw.chromium.launch(channel="chrome", chromium_sandbox=True)
        context = await browser.new_context(
            accept_downloads=False, service_workers="block", offline=True
        )
        seen = []
        screens = {_PROFILE: _LINK, _CLINIC: _SCREEN}

        async def route(r):
            url = r.request.url
            if url == portal.HOME:
                return await r.fulfill(content_type="text/html", body="")
            seen.append(url)
            if url == _GATE:
                return await r.fulfill(
                    content_type="text/html",
                    body=f"<script>setTimeout(()=>location.replace('{_CLINIC}'),10)</script>",
                )
            if url in screens:
                return await r.fulfill(content_type="text/html; charset=utf-8", body=screens[url])
            await r.abort()

        await context.route("**/*", route)
        session = portal.Portal()
        session.page = await context.new_page()
        await session.page.goto(portal.HOME)
        await session.page.set_content(f"""
          <main class="TestsResults__wrap___test"><h1>תוצאות בדיקות</h1>
          <ul class="TestsResults__tabsWrap">
              <li class="active"><a>תוצאות מעבדה אחרונות</a></li>
          </ul>
          <div class="AddNameAndId__wrapFromLobby">
            <span class="AddNameAndId__memberName">Example</span>
            <span class="AddNameAndId__memberID">{"0" * 9}</span>
          </div></main>""")
        session.profile = "Example"
        session.account = records.account_binding("0" * 9)
        session.active = session.dashboard = True
        session.deadline = monotonic() + 180
        yield session, screens, seen
        assert context.pages == [session.page]
        assert all(url in {_PROFILE, _GATE, _CLINIC} for url in seen)
        await browser.close()


async def test_regular_only_returns_first_day_no_slot_clicks_or_private_output(service, capsys):
    session, screens, seen = service
    for choice in (_RADIOS, "<span>זימון לביקור רגיל</span>"):
        screens[_CLINIC] = _SCREEN.replace(_RADIOS, choice)
        result = await availability.clinic_slots(session, _KEY, _DOCTOR)
        assert result == {
            "status": "ok",
            "date": "2035-01-01",
            "times": ["09:30", "10:30"],
            "visit_type": "במרפאה",
        }
        assert seen == [_PROFILE, _GATE, _CLINIC]
        assert session.page.url == portal.HOME and await session.verify()
        seen.clear()
    assert capsys.readouterr() == ("", "")


async def test_never_accepts_direct_urls_and_unverified_owner(service):
    session, _, seen = service
    for key, name in (
        (_PROFILE, _DOCTOR),
        (_KEY + "&x", _DOCTOR),
        ("ABC", _DOCTOR),
        (_KEY, _PROFILE),
        (_KEY, "בדיקה"),
        (_KEY, "בדיקה לדוגמה 3"),
    ):
        assert (await availability.clinic_slots(session, key, name))["status"] == "invalid_input"
    session.deadline = monotonic() - 1
    assert (await availability.clinic_slots(session, _KEY, _DOCTOR))[
        "status"
    ] == "profile_unverified"
    assert not seen


async def test_rejects_bad_launch_target_or_duplicate_link(service):
    session, screens, seen = service
    for markup in (
        _LINK * 2,
        _LINK.replace(_GATE, "https://mc.maccabi4u.co.il.example.invalid/"),
        _LINK.replace(_GATE, "http://mc.maccabi4u.co.il/"),
        f"<form>{_LINK}</form>",
    ):
        screens[_PROFILE] = markup
        assert (await availability.clinic_slots(session, _KEY, _DOCTOR))["status"] != "ok"
        assert seen == [_PROFILE]
        seen.clear()


async def test_rejects_mismatch_ambiguous_controls_or_missing_context(service):
    session, screens, _ = service
    for html in (
        _SCREEN.replace("לדוגמה בדיקה", "לדוגמה בדיקה אחר"),
        _SCREEN.replace(_RADIOS, "<span>זימון לביקור טלפוני</span>"),
        _SCREEN.replace(_RADIOS, _RADIOS * 2),
        _SCREEN.replace(_NEXT, _NEXT * 2),
        _SCREEN.replace("this.ariaChecked='true'", "void 0"),
        _SCREEN.replace("למועד הקרוב ביותר", "אחר"),
        _SCREEN.replace("01/01/35", "01/01/35 03/01/35"),
        _SCREEN.replace("<p>ביקור רגיל</p>", "<p>ביקור מרחוק</p>"),
        _SCREEN.replace(
            "document.querySelector('main').hidden=true;",
            "document.querySelector('h2').textContent='אחר';document.querySelector('main').hidden=true;",
        ),
    ):
        screens[_CLINIC] = html
        result = await availability.clinic_slots(session, _KEY, _DOCTOR)
        assert result["status"] != "ok" and "times" not in result


async def test_expiry_before_return_discards_slots(service, monkeypatch):
    session, _, seen = service
    original = reports._verified

    async def expired(*args):
        if len(session.page.context.pages) == 2:
            page = session.page.context.pages[-1]
            if await page.locator(availability._TIMES).count():
                return False
        return await original(*args)

    monkeypatch.setattr(reports, "_verified", AsyncMock(side_effect=expired))
    assert await availability.clinic_slots(session, _KEY, _DOCTOR) == {
        "status": "profile_unverified"
    }
    assert seen == [_PROFILE, _GATE, _CLINIC]
