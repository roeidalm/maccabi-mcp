"""Offline navigation and privacy checks against synthetic HTML only."""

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
