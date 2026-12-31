"""Offline navigation and privacy checks against synthetic HTML only."""

import os
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from maccabi_mcp import portal


@pytest.fixture
async def page():
    async with async_playwright() as pw:
        options = {}
        if not Path(pw.chromium.executable_path).exists():
            chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
            if not chrome.exists():
                pytest.skip("Install Playwright Chromium for offline browser tests")
            options["executable_path"] = str(chrome)
        browser = await pw.chromium.launch(chromium_sandbox=True, **options)
        page = await browser.new_page(service_workers="block")
        await page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=""))
        await page.goto(portal.HOME)
        yield page
        await browser.close()


async def test_control_must_be_unique_actionable_and_on_origin(page):
    labels = portal.SECTIONS["vaccines"][1]
    await page.set_content("<h2>חיסונים</h2><button hidden>חיסונים</button>")
    assert await portal.visible(page, labels) is None
    await page.set_content("<button><span>חיסונים</span></button><p>חיסונים</p>")
    control = await portal.visible(page, labels)
    assert await control.inner_text() == "חיסונים"
    for markup in [
        "<button>חיסונים</button><button>פנקס חיסונים</button>",
        '<a href="https://example.invalid/">חיסונים</a>',
        "<button disabled>חיסונים</button>",
        '<button aria-hidden="true">חיסונים</button>',
    ]:
        await page.set_content(markup)
        with pytest.raises(portal.PortalError, match="unsafe_or_ambiguous_control"):
            await portal.visible(page, labels)


async def test_no_dashboard_or_unverified_content(page):
    for markup in [
        "<nav>חיסונים</nav><h1>הפניות</h1><article>unrelated</article>",
        "<h1>תיק רפואי</h1><h2>חיסונים</h2><article>unrelated</article>",
        "<h1>חיסונים</h1><h1>הפניות</h1><article>unrelated</article>",
        "<h1>חיסונים</h1><h2>הפניות</h2><article>unrelated</article>",
        "<section><h2>חיסונים</h2></section><section><h2>חיסונים</h2></section>",
        "<section aria-busy='true'><h2>חיסונים</h2></section>",
    ]:
        await page.set_content(f"<main>{markup}</main>")
        with pytest.raises(portal.PortalError, match="section_unverified"):
            await portal.read_rows(page, "", 10, section="vaccines")
    await page.set_content("<main><h1>כל הבקשות</h1><article>unrelated</article></main>")
    with pytest.raises(portal.PortalError, match="section_unverified"):
        await portal.read_rows(page, "", 10, section="commitments")


async def test_scoped_visible_rows_and_filter_after_redaction(page):
    await page.set_content("""
      <main>
        <article>unrelated</article>
        <section><h1>חיסונים</h1>
            <nav><article>unrelated</article></nav>
            <section><h2>הפניות</h2><article>unrelated</article></section>
            <article>example 000000000 <span aria-hidden="true">unrelated</span></article>
            <article style="opacity:0">unrelated</article>
            <article style="visibility:hidden">unrelated</article>
            <article style="display:none">unrelated</article>
            <article>second</article>
        </section>
        <article>unrelated</article>
      </main>""")
    data = await portal.read_rows(page, "", 1, section="vaccines")
    assert data["truncated"]
    assert data["rows"] == ["example [redacted]"]
    for term in ["unrelated", "000000000"]:
        result = await portal.read_rows(page, term, 10, section="vaccines")
        assert result["rows"] == []


async def test_scoped_labs_omit_hidden_data_and_fields(page):
    table = """
    <table>
      <tr><th>שם הבדיקה</th><th>תאריך</th><th>תוצאה</th></tr>
      <tr><td><a href="#unrelated">B12</a></td><td>01/01/2024</td>
      <td>120<span aria-hidden="true">unrelated</span><input value="unrelated"></td></tr>
      <tr class="other"><td>B12</td><td>04/02/2025</td><td>unrelated</td></tr>
    </table>"""
    await page.set_content(f"""
      <style>.other{{display:none}}</style>
      <main>
        <section><h1>תוצאות בדיקות</h1>{table}
          <div aria-hidden="true">{table}</div>
        </section>
        <section><h1>בדיקות דימות</h1>{table}</section>
      </main>""")
    tables = await portal._section_data(page, "labs")
    assert len(tables) == 1
    assert "unrelated" not in tables[0]
    result = portal.search_labs("B12", pages=tables, include_values=True)
    assert result["latest"]["value"] == "120"
    assert result["latest"]["date"] == "2024-01-01"
    assert result["count"] == 1


async def test_switch_during_read_discards_data(page, monkeypatch):
    instance = portal.Portal()
    instance.page = page
    instance.profile = "A"
    await page.set_content("""
      <button aria-label="הצג פרטים של">A</button>
      <main aria-label="חיסונים"><article>excluded</article></main>""")
    assert await instance.verify()

    async def screen(_):
        await page.locator("button").evaluate("el => el.innerText='B'")
        return page

    monkeypatch.setattr(instance, "screen", screen)
    with pytest.raises(portal.PortalError, match="profile_unverified"):
        await instance.private("record", {"section": "vaccines", "contains": "", "limit": 1})


async def test_login_boundary_profile_review_and_mismatch(page):
    p = portal.Portal()
    p.page = page
    p.deadline = portal.monotonic() + 120
    await page.set_content("""
        <header><label for='member'>הצג פרטים של</label>
        <select id='member'><option>Example A</option><option>Example B</option></select></header>
    """)
    assert (await p.dispatch("wait", {}))["status"] == "profile_review_required"
    blocked = await p.dispatch("labs", {})
    assert blocked["status"] == "profile_review_required"
    assert set(blocked) == {"status", "instruction", "pending"}
    review = await p.dispatch("profile", {})
    assert review["profile"] == "Example A"
    assert (await p.dispatch("bind", {"binding": review["binding"]}))["status"] == "connected"
    await page.locator("select").select_option(label="Example B")
    assert (await p.dispatch("status", {}))["status"] == "login_required"
    assert not p.active


async def test_reject_lookalike_login_origin(page):
    await page.goto("https://mac.maccabi4u.co.il.example.invalid/login")
    with pytest.raises(portal.PortalError):
        await portal.require_login_page(page)
    await page.goto("https://mac.maccabi4u.co.il/login")
    await portal.require_login_page(page)


async def test_active_browser_reused_across_reads_until_site_logout(page, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(portal, "monotonic", lambda: now[0])
    header = '<header><button aria-label="הצג פרטים של">Example</button></header>'
    page_html = header + '<a href="/synthetic">תוצאות בדיקות</a>'
    labs = (
        header
        + """
        <main><h1>תוצאות בדיקות</h1>
        <table><tr><th>שם הבדיקה</th><th>תאריך</th></tr>
        <tr><td>B12</td><td>12/01/2024</td></tr></table></main>"""
    )
    visits = []

    async def respond(route):
        visits.append(route.request.url)
        markup = page_html if route.request.url == portal.HOME else labs
        await route.fulfill(content_type="text/html; charset=utf-8", body=markup)

    await page.route("**/*", respond)
    await page.goto(portal.HOME)
    p = portal.Portal()
    p.page = page
    p.deadline = now[0] + 180
    assert (await p.dispatch("wait", {}))["status"] == "profile_review_required"
    profile = await p.dispatch("profile", {})
    assert profile["profile"] == "Example"
    assert (await p.dispatch("bind", {"binding": profile["binding"]}))["status"] == "connected"

    for _ in range(2):
        now[0] += 480
        before = len(visits)
        state = await p.dispatch("status", {})
        assert state["local_idle_seconds_remaining"] == 120 and len(visits) == before
        result = await p.dispatch("labs", {"query": "B12"})
        assert result["latest"]["date"] == "2024-01-12"
        assert p.page is page
    await page.goto("https://mac.maccabi4u.co.il/login")
    result = await p.dispatch("labs", {"query": "B12"})
    assert result["status"] == "login_required" and "latest" not in result
    assert p.page is None and not p.profile


async def test_sms_request_confirmation_and_verified_code_target(page):
    await page.goto("https://mac.maccabi4u.co.il/login")
    p = portal.Portal()
    p.page = page
    await page.set_content("""<button onclick="this.disabled=true; document.querySelector('input').hidden=false">שליחת קוד</button>
        <input autocomplete="one-time-code" hidden>""")
    assert await portal.signin.challenge(page, "sms", timeout=2) == {"status": "otp_required"}
    assert await page.locator("button").is_disabled()
    assert await p.otp("0" * 6) == {"status": "verifying"}
    assert await page.locator("input").input_value() == "0" * 6


async def test_sms_never_uses_identifier_or_phone_or_sends_twice(page):
    await page.goto("https://mac.maccabi4u.co.il/login")
    p = portal.Portal()
    p.page = page
    await page.set_content("""<span>קוד שנשלח</span><input aria-label="מספר תעודת זהות" maxlength="6">
        <button onclick="this.dataset.count=1+Number(this.dataset.count||0)">שליחת קוד</button>""")
    with pytest.raises(portal.PortalError, match="unsupported_otp_layout"):
        await p.otp("0" * 6)
    with pytest.raises(portal.PortalError, match="sms_screen_unrecognized"):
        await portal.signin.challenge(page, "sms", timeout=1.1)
    assert await page.locator("button").get_attribute("data-count") == "1"
    assert await page.locator("input").input_value() == ""


async def test_phone_challenge_is_not_assumed_from_method_click(page):
    await page.goto("https://mac.maccabi4u.co.il/login")
    await page.set_content("<h1>בחירת אופן ההזדהות</h1>")
    assert (await portal.signin.challenge(page, "push", timeout=0.2))[
        "status"
    ] == "awaiting_phone_redirect"
    await page.set_content("<h1>אשרו את ההודעה</h1>")
    assert (await portal.signin.challenge(page, "push"))["status"] == "approve_on_phone"
    await page.set_content("<h1>הקלידו את הקוד</h1>" + '<input maxlength="1">' * 6)
    assert (await portal.signin.challenge(page, "push"))["status"] == "otp_required"


async def test_otp_clicks_labeled_arrow_not_resend(page):
    await page.goto("https://mac.maccabi4u.co.il/login")
    p = portal.Portal()
    p.page = page
    await page.set_content(
        """<form><span>מה הקוד שקיבלת?</span>"""
        + '<input maxlength="1">' * 6
        + """
        <button type="button" aria-label="המשך" onclick="document.title='verified'"><svg></svg></button>
        <button type="button" onclick="document.title='resent'">שלחו לי שוב</button></form>"""
    )
    assert (await p.otp("0" * 6))["step"] == "verification_button"
    assert await page.title() == "verified"


async def test_otp_skips_offsite_form_and_reports_failure_without_private_text(page):
    await page.goto("https://mac.maccabi4u.co.il/login")
    p = portal.Portal()
    p.page = page
    await page.set_content("""<form action="https://example.invalid/">
      <input autocomplete="one-time-code"><button type="submit" aria-label="כניסה"></button></form>""")
    assert await portal.signin.code_fields(page) is None
    assert await portal.signin.verify_button(page, None) is None
    await page.set_content("<span>הקוד שהוזן שגוי private-text</span>")
    p.deadline = portal.monotonic() + 20
    assert (await p.wait_for_profile()) == {"status": "code_rejected"}
    assert p.page is None


async def test_sms_form_identifies_icon_with_hidden_label_and_ignores_resend(page):
    await page.goto("https://mac.maccabi4u.co.il/login")
    await page.set_content("""<form><input autocomplete="one-time-code">
      <button type="button">שלחו לי שוב</button>
      <button type="submit" aria-label="מעבר לשלב הבא"><svg/></button></form>""")
    fields = await portal.signin.code_fields(page)
    button = await portal.signin.verify_button(page, fields)
    assert await button.get_attribute("type") == "submit"
    await button.evaluate("el => el.ariaLabel = 'שלחו לי שוב'")
    with pytest.raises(portal.PortalError, match="ambiguous_verification_button"):
        await portal.signin.verify_button(page, fields)


async def test_desktop_sms_confirms_once_without_triggering_an_unrelated_icon(page):
    await page.goto("https://mac.maccabi4u.co.il/login")
    p = portal.Portal()
    p.page = page
    await page.set_content("""<main>
    <button type="button" onclick="document.title+='change'">לשלוח למספר אחר</button>
    <div class="otpForm">
      <input id="otp-input" type="text" maxlength="6" autocomplete="one-time-code"
             oninput="document.getElementById('sendOtp').disabled=this.value.length!==6">
      <button id="sendOtp" aria-label="שלח קוד" disabled onclick="document.title+='verified'"></button>
    </div>
    <button onclick="document.title+='unrelated'">המשך</button>
    <button id="sendOtpMobile" hidden onclick="document.title+='mobile'">המשך</button>
    <button onclick="document.title+='resend'">תשלחו לי שוב</button>
    <button onclick="document.title+='other'"><img alt="" /></button></main>""")
    assert (await portal.signin.challenge(page, "sms"))["status"] == "otp_required"
    result = await p.otp("0" * 6)
    assert result.get("step") == "verification_button"
    assert await page.title() == "verified"
    with pytest.raises(portal.PortalError, match="invalid_otp_state"):
        await p.otp("0" * 6)
    assert await page.title() == "verified"


async def test_sms_never_guesses_an_icon_or_uses_an_unrelated_send_button(page):
    await page.goto("https://mac.maccabi4u.co.il/login")
    await page.set_content("""<div class="otpForm">
      <input id="otp-input" maxlength="6" autocomplete="one-time-code">
      <button id="sendOtp" aria-label="שלח שוב"></button></div>
      <button><svg></svg></button><button aria-label="שלח קוד"></button>""")
    fields = await portal.signin.code_fields(page)
    assert await portal.signin.verify_button(page, fields) is None
    await page.locator("#sendOtp").evaluate(
        "el=>{el.ariaLabel='שלח קוד'; document.body.appendChild(el)}"
    )
    assert await portal.signin.verify_button(page, fields) is None


async def test_profile_anchor_and_no_false_match_for_link_to_my_details(page):
    await page.set_content('<header><a role="button">הצג פרטים של:<br>Example</a></header>')
    assert await portal.active_profile(page) == "Example"
    await page.set_content('<header><a role="button">הצג פרטים שלי</a></header>')
    assert await portal.active_profile(page) is None


async def test_incorrect_code_is_recognized_without_exporting_site_text(page):
    await page.goto("https://mac.maccabi4u.co.il/login")
    await page.set_content("<p>זה לא הקוד ששלחנו, אפשר לנסות שוב</p><p>private-text</p>")
    assert await portal.signin.login_issue(page) == "code_rejected"


async def test_verification_control_cannot_initiate_an_sms(page):
    await page.goto("https://mac.maccabi4u.co.il/login")
    await page.set_content("""<div class="otpForm">
        <input disabled id="otp-input" autocomplete="one-time-code">
        <button id="sendOtp" aria-label="שלח קוד" onclick="document.title='clicked'"></button>
    </div>""")
    with pytest.raises(portal.PortalError, match="sms_screen_unrecognized"):
        await portal.signin.challenge(page, "sms", timeout=0.5)
    assert not await page.title()


async def test_desktop_sms_to_encrypted_offline_lab_lookup(page, tmp_path, monkeypatch):
    """Use real selectors, collector and storage with all browser requests intercepted."""
    for name, path in [
        ("MACCABI_ARCHIVE_DIR", tmp_path / "private"),
        ("CREDENTIALS_DIRECTORY", tmp_path / "keys"),
    ]:
        path.mkdir(mode=0o700)
        monkeypatch.setenv(name, str(path))
    key = tmp_path / "keys" / "maccabi-archive-key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o400)
    header = '<header><button aria-label="הצג פרטים של">Example</button></header>'
    login = "https://mac.maccabi4u.co.il/login"
    pages = {
        login: f"""<div class="otpForm"><input id="otp-input" autocomplete="one-time-code"
            maxlength="6"><button aria-label="שלח קוד" id="sendOtp"
            onclick="location.href='{portal.HOME}'"></button></div>""",
        portal.HOME: header + '<a href="/synthetic">תוצאות בדיקות</a>',
        portal.HOME + "synthetic": header
        + """<main><h1>תוצאות בדיקות</h1><table>
          <tr><th>שם הבדיקה</th><th>תאריך</th><th>תוצאה</th></tr>
          <tr><td>B12</td><td>12/01/2024</td><td>120</td></tr></table></main>""",
    }
    await page.route(
        "**/*",
        lambda route: route.fulfill(
            content_type="text/html; charset=utf-8", body=pages.get(route.request.url, "")
        ),
    )
    await page.goto(login)
    service = portal.Portal()
    service.account = portal.records.account_binding("0" * 9)
    service.page = page
    service.deadline = portal.monotonic() + 60
    assert (await service.dispatch("otp", {"code": "0" * 6}))["step"] == "verification_button"
    assert (await service.dispatch("wait", {}))["status"] == "profile_review_required"
    profile = await service.dispatch("profile", {})
    assert profile["profile"] == "Example"
    assert (await service.dispatch("bind", {"binding": profile["binding"]}))[
        "status"
    ] == "connected"
    report = await service.dispatch("sync", {"section": "labs"})
    assert report["stored_rows"] == 1
    await service.dispatch("logout", {})
    data = (tmp_path / "private" / "snapshot.enc").read_bytes()
    assert b"Example" not in data and b"2024-01-12" not in data
    offline = portal.Portal()
    result = await offline.dispatch("labs", {"query": "B12"})
    assert result["latest"]["date"] == "2024-01-12"
    assert offline.page is None


async def test_signed_in_dashboard_and_encrypted_cards(page, tmp_path, monkeypatch):
    for setting, dirname in [("MACCABI_ARCHIVE_DIR", "data"), ("CREDENTIALS_DIRECTORY", "keys")]:
        directory = tmp_path / dirname
        directory.mkdir(mode=0o700)
        monkeypatch.setenv(setting, str(directory))
    key = tmp_path / "keys" / "maccabi-archive-key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o400)
    ident = "0" * 9
    shell = """
        <header><a class="Logout__iconText" href="/exit">התנתקות</a></header>
        <span class="TimeGreetingText-module__name">Example</span>
        <button class="Navigation__buttonExpand" onclick="document.querySelector('nav').hidden=false">תיק רפואי</button>
        <nav hidden>
            <a class="Navigation__navLink" href="/lab">תוצאות בדיקות</a>
            <a class="Navigation__navLink" href="/history">סיכומי ביקור</a>
        </nav>"""
    labs = f"""<main class="TestsResults__wrap___test"><h1>תוצאות בדיקות</h1>
        <ul class="TestsResults__tabsWrap">
          <li><a href="#" onclick="this.parentNode.className='active';document.getElementById('badge').hidden=false">תוצאות מעבדה אחרונות</a></li>
        </ul>
        <div id="badge" class="AddNameAndId__wrapFromLobby" hidden>
          <span class="AddNameAndId__memberID">{ident}</span>
          <span class="AddNameAndId__memberName">Example</span>
        </div>
        <div class="Results__lasttests"><article class="ResultsRow__testItemLine">
           <div class="ResultsRow__tNameNdate"><span class="ResultsRow__bold500">B12</span>
           <span class="ResultsRow__labDate">01/01/24</span></div>
        </article></div></main>"""
    history = """<div class="App__inner___test">
        <h1>סיכומי ביקור</h1>
        <div class="PastVisitsTimeline__lazyLoadingList"><div class="module__listitem">
         <div class="module__SideStripe color-0"></div><div>Example</div>
         <span>Example visit on 01/01/24</span><button>IGNORED</button>
        </div></div></div>"""
    pages = {
        portal.HOME: shell,
        portal.HOME + "lab": shell + labs,
        portal.HOME + "history": shell + history,
    }
    await page.route(
        "**/*",
        lambda r: r.fulfill(
            content_type="text/html; charset=utf-8", body=pages.get(r.request.url, "")
        ),
    )
    await page.goto(portal.HOME)
    service = portal.Portal()
    service.page = page
    service.deadline = portal.monotonic() + 120
    service.account = portal.records.account_binding(ident)
    assert (await service.dispatch("wait", {}))["status"] == "profile_review_required"
    assert (await service.dispatch("sync", {"section": "labs"}))[
        "status"
    ] == "profile_review_required"
    profile = await service.dispatch("profile", {})
    assert profile["profile"] == "Example" and ident not in str(profile)
    assert (await service.dispatch("bind", {"binding": profile["binding"]}))[
        "status"
    ] == "connected"
    for section in ("labs", "visits"):
        receipt = await service.dispatch("sync", {"section": section})
        assert receipt["status"] == "limited" and receipt["stored_rows"] == 1
    assert (await service.dispatch("sync", {"section": "appointments"}))["status"] == "unreadable"
    assert (await service.dispatch("labs", {"source": "portal", "query": "B12"}))["limited"]
    pages[portal.HOME + "history"] = shell + history.replace("color-0", "color-1")
    assert (await service.dispatch("sync", {"section": "visits"}))["status"] == "unreadable"
    assert (await service.dispatch("record", {"section": "visits"}))["rows"] == [
        "Example visit on 01/01/24"
    ]
    await page.locator(".AddNameAndId__memberID").evaluate("el=>el.innerText='1'.repeat(9)")
    assert (await service.dispatch("status", {}))["status"] == "login_required"
    assert (await portal.Portal().dispatch("labs", {"query": "B12"}))["latest"][
        "date"
    ] == "2024-01-01"


async def test_dashboard_wont_open_foreign_or_ambiguous_targets(page):
    for html in (
        '<a href="https://example.invalid/">Open</a>',
        "<a hidden>Open</a>",
        "<button>Open</button>" * 2,
    ):
        await page.set_content(html)
        with pytest.raises(portal.PortalError, match="unsafe_or_ambiguous_control"):
            await portal.online._click(page, page.locator("a:visible,button:visible"))
        assert page.url == portal.HOME


_APPOINTMENT_NOTICE = """<h1>תורים עתידיים</h1>
    <div>באפשרותך לצפות בכל התורים העתידיים שנקבעו עבורך.
      לעריכה או ביטול יש ללחוץ על פרטי התור</div>
    <span class="FutureAppointments__secondaryTitle">
      למתן הרשאה להעברה פרטי תורים מגופי קבוצת מכבי יש
      <button onclick="document.title='permission'">ללחוץ כאן</button>
    </span>"""
_REQUESTS = """<h1>החזרים אישורים והתחייבויות</h1>
    <div class="StatusRequest__wrapStatusReq">
      <button class="module__link" onclick="document.title='changed'">כל הבקשות</button>
      <p>לא נמצאו בקשות או אישורי תרופות מהשנה האחרונה</p>
    </div>"""
_SENSITIVITY = """<h1>רגישות לתרופות</h1>
    <div class="NoSensitivities__wrap"><h2>לא מעודכנת רגישות לתרופות</h2></div>"""
_PRESCRIPTIONS = """<h1>התרופות והמרשמים שלך</h1>
    <ul class="LobbyHeader__tabsWrap">
      <li class="active"><a>כל התרופות</a></li>
      <li><a onclick="this.parentNode.previousElementSibling.className='';
        this.parentNode.className='active';document.getElementById('notice').hidden=false">
        מרשמים בתוקף</a></li>
    </ul>
    <div id="notice" hidden class="NoMedicationsResults__noMedswrap">לא נמצאו תוצאות</div>"""


async def test_dashboard_empty_requires_verified_member_before_and_after(page):
    import hmac

    service = portal.Portal()
    service.page, service.active, service.dashboard = page, True, True
    service.profile = "Example"
    identifier = "0" * 9
    salt = os.urandom(32)
    service.account = {
        "salt": salt.hex(),
        "tag": hmac.digest(salt, identifier.encode(), "sha256").hex(),
    }
    for section, content in (
        ("appointments", _APPOINTMENT_NOTICE),
        ("appointments", _APPOINTMENT_NOTICE.replace("ללחוץ כאן", "לחץ כאן")),
        ("allergies", _SENSITIVITY),
        ("prescriptions", _PRESCRIPTIONS),
        ("commitments", _REQUESTS),
        ("reimbursements", _REQUESTS),
    ):
        label = portal.online.SUPPORTED_CARDS[section][1]
        await page.set_content(f"""
          <header><a class="Logout__iconText">התנתקות</a></header>
          <span class="TimeGreetingText-module__name">Example</span>
          <button class="Navigation__buttonExpand">תיק רפואי</button>
          <a class="Navigation__navLink" onclick="show(false)">{label}</a>
          <a class="Navigation__navLink" onclick="show(true)">תוצאות בדיקות</a>
          <main id="latest" class="TestsResults__wrap___example">
            <h1>תוצאות בדיקות</h1>
            <ul class="TestsResults__tabsWrap">
              <li class="active"><a>תוצאות מעבדה אחרונות</a></li>
            </ul>
            <div class="AddNameAndId__wrapFromLobby">
              <span class="AddNameAndId__memberName">Example</span>
              <span class="AddNameAndId__memberID">{identifier}</span>
            </div>
          </main>
          <main id="section" hidden class="App__inner___example">{content}</main>
          <script>function show(labs) {{
            document.getElementById('latest').hidden=!labs;
            document.getElementById('section').hidden=labs;
          }}</script>""")
        result = await portal.online.collect(service, section)
        assert result == {"rows": [], "pages": 1, "truncated": True, "observed_empty": section}
        assert await service.verify() and not await page.title()

    # If a different filter is selected the empty notice has no supported scope.
    await page.locator(".module__link").evaluate("el=>el.textContent='Other'")
    with pytest.raises(portal.PortalError, match="no_readable_rows"):
        await portal.online.collect(service, "commitments")
    assert await service.verify()
    await page.locator(".module__link").evaluate("el=>el.textContent='כל הבקשות'")
    await page.evaluate("""() => {
        const previous = window.show;
        window.show = labs => {
          previous(labs);
          if (labs) document.querySelector('.AddNameAndId__memberID').innerText='1'.repeat(9);
        };
    }""")
    with pytest.raises(portal.PortalError, match="profile_unverified"):
        await portal.online.collect(service, "commitments")


async def test_reject_unverified_or_ambiguous_empty_notices(page):
    for section, markup in (
        ("appointments", _APPOINTMENT_NOTICE.replace("ללחוץ כאן", "Other")),
        ("appointments", _APPOINTMENT_NOTICE.replace("שנקבעו עבורך", "שנקבעו")),
        ("appointments", _APPOINTMENT_NOTICE + "<span>Additional text</span>"),
        ("appointments", _APPOINTMENT_NOTICE + "<iframe></iframe>"),
        ("appointments", _APPOINTMENT_NOTICE + "<ul></ul>"),
        ("appointments", _APPOINTMENT_NOTICE + "<a href='#'></a>"),
        ("appointments", _APPOINTMENT_NOTICE + '<div class="AppointmentCard"></div>'),
        ("appointments", _APPOINTMENT_NOTICE + "<button>לחץ כאן</button>"),
        ("commitments", _REQUESTS.replace("מהשנה האחרונה", "מהחודש האחרון")),
        ("reimbursements", _REQUESTS.replace("<p>", "<p aria-hidden='true'>")),
        ("prescriptions", _PRESCRIPTIONS.replace('id="notice" hidden', 'id="notice"')),
        ("allergies", _SENSITIVITY.replace("<h2>", "<h2 hidden>")),
        ("allergies", _SENSITIVITY + "<form><button>Consent</button></form>"),
        ("allergies", _SENSITIVITY + '<div class="module__listitem">Record</div>'),
        ("allergies", _SENSITIVITY + '<div class="Loading">Loading</div>'),
        ("allergies", _SENSITIVITY + '<div aria-busy="true">Updating</div>'),
        ("allergies", _SENSITIVITY + '<span class="TimeGreetingText-module__name">Other</span>'),
        ("allergies", _SENSITIVITY + '<div class="App__inner___duplicate">Other</div>'),
    ):
        await page.set_content(
            '<span class="TimeGreetingText-module__name">Example</span>'
            f'<main class="App__inner___example">{markup}</main>'
        )
        assert not await page.evaluate(
            portal.online._EMPTY,
            {
                "name": "Example",
                "section": section,
                "heading": portal.online._EMPTY_HEADINGS[section],
                "tab": "מרשמים בתוקף",
            },
        )


async def test_appointment_notice_rechecked_and_discarded_if_rows_arrive(page, monkeypatch):
    await page.set_content(f"""
        <span class="TimeGreetingText-module__name">Example</span>
        <a class="Navigation__navLink">תורים עתידיים</a>
        <main class="App__inner___example">{_APPOINTMENT_NOTICE}</main>""")
    evaluate = page.evaluate
    checks = []

    async def delayed_list(script, args):
        result = await evaluate(script, args)
        if script == portal.online._EMPTY:
            checks.append(result)
            await evaluate(
                "document.querySelector('main').append(document.createElement('article'))"
            )
        return result

    monkeypatch.setattr(page, "evaluate", delayed_list)
    with pytest.raises(portal.PortalError, match="no_readable_rows"):
        await portal.online._empty_card(page, "appointments", "Example")
    assert checks == [True, False]
    assert not await page.title()


async def test_lazy_cards_require_a_stable_prefix(page, monkeypatch):
    monkeypatch.setattr(portal.collector, "_MAX_PAGES", 2)
    for tamper in (False, True):
        await page.set_content("""
        <span class="TimeGreetingText-module__name">Example</span>
        <main class="App__inner___test">
          <h1>Example</h1>
          <div style="height:2000px"></div>
          <div class="item"><div class="module__SideStripe color-0"></div>
             <span>Example</span><span class="record">First</span></div>
        </main>""")
        await page.evaluate(
            """tamper => {
          window.onscroll=()=>{
            window.onscroll=null;
            const row=document.querySelector('.item');
            const next=row.cloneNode(true);
            next.querySelector('.record').innerText='Second';
            row.after(next);
            if(tamper)row.querySelector('.record').innerText='Changed';
          }
        }""",
            tamper,
        )
        task = portal.online._timeline(page, "Example", "Example", "", ".item", True)
        if tamper:
            with pytest.raises(portal.PortalError, match="ambiguous_section"):
                await task
        else:
            result = await task
            assert result["rows"] == ["First", "Second"] and result["pages"] == 2
        await page.evaluate("window.scrollTo(0,0)")


@pytest.mark.parametrize(
    "markup",
    [
        '<select aria-label="הצג פרטים של"><option>Example</option><option>Example</option></select>',
        '<button aria-label="הצג פרטים של">Example</button>' * 2,
        '<select aria-label="הצג פרטים של" multiple><option selected>Example</option></select>',
    ],
)
async def test_ambiguous_legacy_profile_fails_closed(page, markup):
    await page.set_content(markup)
    assert await portal.active_profile(page) is None
