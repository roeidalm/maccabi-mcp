"""Synthetic Hebrew screens only. Every request, including navigation, is intercepted."""

from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from maccabi_mcp import actions

DOCTOR = "ד״ר בדיקה לדוגמה"
SLOT = (DOCTOR, "2027-02-09", "16:50")
ROW = """
  <article>
    <h3>ד"ר בדיקה לדוגמה</h3><span>09/02/27</span> שעה 16:50
    <button onclick="done('התור בוטל בהצלחה')">ביטול תור</button>
  </article>
"""
SCHEDULE = """
  <section>
    <h3>ד"ר בדיקה לדוגמה</h3>
    <button onclick="this.parentElement.hidden=true; show('types')">זימון תור</button>
  </section>
  <section id="types" hidden>
    <h3>ד"ר בדיקה לדוגמה</h3>
    <button onclick="show('schedule')">ביקור רגיל</button>
    <div id="schedule" hidden>
      <h2>תורים פנויים ליום ב׳ 09/02/27</h2>
      <button disabled>15:25</button>
      <button onclick="show('next')">16:50</button>
      <button id="next" hidden onclick="this.closest('section').hidden=true; show('review')">
         זימון התור
      </button>
    </div>
  </section>
  <article id="review" hidden>
    <h2>פרטי התור לאישורך</h2>
    <h3>תור לד"ר בדיקה לדוגמה</h3>
    ביקור במרפאה | יום ב׳ 09/02/26 | שעה 16:50
    <div>הנחיות לפני ביקור</div>
    <button onclick="done('התור זומן בהצלחה')">אישור וקביעת התור</button>
  </article>
"""
QUESTION = """
  <button onclick="this.hidden=true; show('provider')">שליחת בקשה לרופא/ה בנושאים:</button>
  <section id="provider" hidden>
    <button onclick="show('topic')">ד"ר בדיקה לדוגמה</button>
    <button id="topic" hidden onclick="show('form')">שאלה בנושא אחר</button>
    <div id="form" hidden>
      <textarea></textarea>
      <button onclick="this.closest('section').hidden=true; show('review');
        document.querySelector('p').textContent = document.querySelector('textarea').value">
        המשך
      </button>
    </div>
  </section>
  <article id="review" hidden>
    <h3>ד"ר בדיקה לדוגמה</h3>
    שאלה בנושא אחר
    <p></p>
    <input value="000">
    <button onclick="done('הבקשה נשלחה בהצלחה')">אישור ושליחת הבקשה</button>
  </article>
"""


@pytest.fixture
async def page():
    async with async_playwright() as pw:
        options = {}
        if not Path(pw.chromium.executable_path).exists():
            chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
            if not chrome.exists():
                pytest.skip("Install Playwright Chromium to run the offline action tests")
            options["executable_path"] = str(chrome)
        browser = await pw.chromium.launch(**options)
        page = await browser.new_page()
        await page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=""))
        await page.goto("https://online.maccabi4u.co.il/fixture")
        yield page
        await browser.close()


async def screen(page, html):
    await page.set_content(f"""
        <meta charset="utf-8"><main dir="rtl">{html}</main>
        <script>
          window.clicks = 0;
          function show(id) {{document.getElementById(id).hidden = false;}}
          function done(msg) {{window.clicks++; document.querySelector('main').innerText = msg;}}
        </script>
    """)


async def test_upcoming_and_cancel_once(page):
    await screen(page, "<h1>תורים עתידיים</h1>" + ROW)
    result = await actions.list_appointments(page)
    assert result["appointments"][0]["date"] == "2027-02-09"
    action = await actions.prepare_cancellation(page, *SLOT)
    assert "ביטול תור" in action.preview["review"]
    assert await page.evaluate("window.clicks") == 0
    assert (await action.commit())["status"] == "confirmed"
    with pytest.raises(actions.ActionError):
        await action.commit()
    assert await page.evaluate("window.clicks") == 1


async def test_refuse_duplicate_and_prefix(page):
    await screen(page, "<h1>תורים עתידיים</h1>" + ROW + ROW)
    with pytest.raises(actions.ActionError):
        await actions.prepare_cancellation(page, *SLOT)
    await screen(page, "<h1>תורים עתידיים</h1>" + ROW)
    with pytest.raises(actions.ActionError):
        await actions.prepare_cancellation(page, "בדיקה", *SLOT[1:])
    assert await page.evaluate("window.clicks") == 0


async def test_slot_selection_and_booking(page):
    await screen(page, SCHEDULE)
    results = await actions.list_slots(page, DOCTOR)
    assert results["slots"] == [{"date": SLOT[1], "time": SLOT[2]}]
    # Review page year differs from the one requested.
    await screen(page, SCHEDULE)
    with pytest.raises(actions.ActionError):
        await actions.prepare_booking(page, *SLOT)
    assert await page.evaluate("window.clicks") == 0
    await screen(page, SCHEDULE.replace("09/02/26", "09/02/27"))
    action = await actions.prepare_booking(page, *SLOT)
    assert "הנחיות לפני ביקור" in action.preview["review"]
    assert await page.evaluate("window.clicks") == 0
    assert (await action.commit())["status"] == "confirmed"
    assert await page.evaluate("window.clicks") == 1


async def test_question_and_commit(page):
    await screen(page, QUESTION)
    question = "מתי ניתן להיפגש?"
    action = await actions.prepare_message(page, DOCTOR, question)
    assert question in action.preview["review"]
    assert await page.evaluate("window.clicks") == 0
    assert (await action.commit())["status"] == "confirmed"
    assert await page.evaluate("window.clicks") == 1


async def test_question_rejects_change_and_expiry(page):
    for change in ("display", "field", "expiry"):
        await screen(page, QUESTION)
        action = await actions.prepare_message(page, DOCTOR, "בדיקה")
        if change == "display":
            await page.locator("p").evaluate("el => el.innerText='שינוי'")
        elif change == "field":
            await page.locator("input").fill("111")
        else:
            action._created -= 1000
        with pytest.raises(actions.ActionError):
            await action.commit()
        assert await page.evaluate("window.clicks") == 0


async def test_invalid_input_and_wrong_origin(page):
    await screen(page, QUESTION)
    for message in ("", "א" * 251, "a/b"):
        with pytest.raises(actions.ActionError):
            await actions.prepare_message(page, DOCTOR, message)
    with pytest.raises(actions.ActionError):
        await actions.prepare_booking(page, DOCTOR, "2027-02-29", "17:13")
    await page.goto("https://online.maccabi4u.co.il.invalid/")
    with pytest.raises(actions.ActionError):
        await actions.prepare_message(page, DOCTOR, "בדיקה")


async def test_same_day_periods_and_no_cross_day_booking(page):
    tabs = """
      <button role="tab" onclick="document.querySelector('#time').innerText='08:45'">בוקר</button>
      <button role="tab" onclick="document.querySelector('#time').innerText='16:50'">ערב</button>
      <button disabled role="tab" onclick="done('bad')">צהריים</button>
      <button id="time">16:50</button>
    """
    html = SCHEDULE.replace("""<button onclick="show('next')">16:50</button>""", tabs)
    await screen(page, html)
    slots = (await actions.list_slots(page, DOCTOR))["slots"]
    assert slots == [{"date": SLOT[1], "time": "08:45"}, {"date": SLOT[1], "time": "16:50"}]
    await screen(page, html)
    with pytest.raises(actions.ActionError):
        await actions.prepare_booking(page, DOCTOR, "2027-02-10", "08:45")
    assert await page.evaluate("window.clicks") == 0


async def test_refuse_modified_question_or_external_destination(page):
    for html in (
        QUESTION.replace(
            "querySelector('textarea').value", "querySelector('textarea').value + '!'"
        ),
        QUESTION.replace('onclick="done(', 'formaction="https://example.invalid/" onclick="done('),
    ):
        await screen(page, html)
        with pytest.raises(actions.ActionError):
            await actions.prepare_message(page, DOCTOR, "טקסט לדוגמה")
        assert await page.evaluate("window.clicks") == 0


async def test_unknown_after_unsuccessful_confirmation_no_replay(page):
    # Emulate a lost response after clicking. No network is used.
    html = ROW.replace("done('התור בוטל בהצלחה')", "window.close()")
    await screen(page, "<h1>תורים עתידיים</h1>" + html)
    action = await actions.prepare_cancellation(page, *SLOT)
    assert (await action.commit())["status"] == "unknown"
    with pytest.raises(actions.ActionError):
        await action.commit()


async def test_cancellation_opens_only_date_details(page):
    listing = """
      <div>
        <h1>תורים עתידיים</h1>
        <h3>ד"ר בדיקה לדוגמה</h3>
        <button onclick="this.parentElement.hidden=true; show('details')">09/02/27</button>
        16:50
      </div>
    """
    await screen(page, listing + f"<section id='details' hidden>{ROW}</section>")
    action = await actions.prepare_cancellation(page, *SLOT)
    assert await page.evaluate("window.clicks") == 0
    assert action.preview["action"] == "cancel"
    await screen(page, listing.replace("<button ", '<button aria-label="ביטול תור" '))
    with pytest.raises(actions.ActionError):
        await actions.prepare_cancellation(page, *SLOT)
    assert await page.locator("button").is_visible()


async def test_appointment_details_are_minimized(page):
    private = [
        "0" * 9,
        "050-000-0000",
        "+972 (3) 0000000",
        "test+demo@example.invalid",
        "*3555",
    ]
    html = ROW.replace("<button", "<p>" + " | ".join(private) + "</p><button")
    await screen(page, "<h1>תורים עתידיים</h1>" + html)
    result = await actions.list_appointments(page)
    details = result["appointments"][0]["details"]
    assert details.count("[redacted]") == len(private)
    assert not any(value in details for value in private)
    assert "09/02/27" in details and "16:50" in details and "לדוגמה" in details


async def test_hidden_form_binding_is_private_and_rechecked(page):
    field = '<input type="hidden" id="recipient" name="recipient" value="private-fixture-id">'
    await screen(page, QUESTION.replace('<input value="000">', field))
    action = await actions.prepare_message(page, DOCTOR, "בדיקה")
    assert "private-fixture-id" not in str(action.preview)
    await page.locator("#recipient").evaluate("el => el.value = 'different-id'")
    with pytest.raises(actions.ActionError, match="changed"):
        await action.commit()
    assert await page.evaluate("window.clicks") == 0


async def test_appointments_are_capped(page):
    await screen(page, "<h1>תורים עתידיים</h1>" + ROW * 21)
    result = await actions.list_appointments(page)
    assert len(result["appointments"]) == 20
    assert result["truncated"] is True
