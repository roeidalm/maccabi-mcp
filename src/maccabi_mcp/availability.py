"""Read the first regular clinic day in an isolated tab. Never select a time."""

import asyncio
import re
from contextlib import suppress
from urllib.parse import parse_qs, urlsplit

from . import actions, directory, online, reports
from . import portal as site

_NAME = '[class*="DoctorDetails__name"]:visible'
_RADIO = "button[aria-checked]:visible"
_TIMES = '[class*="TimeSelect__pickTimeWrap"]:visible'
_CONTINUE = "המשך להצגת תורים פנויים"
_REGULAR = "ביקור רגיל"
_VISIBLE = """el => el.checkVisibility({visibilityProperty:true, opacityProperty:true})
    && !el.closest('[hidden],[aria-hidden=true],[aria-busy=true],[inert],form,dialog,[role=dialog]')"""


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(r"""[א-ת ׳'״".־-]{2,100}""", value):
        return ()
    value = re.sub(r"""^ד["״׳']?ר +""", "", value.strip())
    tokens = re.findall(r"[א-ת]+", re.sub(r"""[׳'״".]""", "", value))
    return tuple(sorted(tokens)) if len(tokens) >= 2 else ()


async def _one(locator):
    return await locator.count() == 1 and await locator.evaluate(_VISIBLE)


async def _doctor(page, expected):
    name = page.locator(_NAME)
    return (
        site.on_host(page, site.PORTAL)
        and await _one(name)
        and _name((await name.inner_text()).strip()) == expected
        and site.on_host(page, site.PORTAL)
    )


async def _regular(page, *, final=False):
    radios = page.locator(_RADIO)
    if await radios.count():
        normal = radios.filter(has_text=online._exact(_REGULAR))
        return (
            await _one(normal)
            and await normal.get_attribute("aria-checked") == "true"
            and await page.locator('button[aria-checked="true"]:visible').count() == 1
        )
    if final:
        label = page.get_by_text(re.compile(r"(?:^|\s)(?:זימון ל)?ביקור רגיל(?:$|\s)"))
    else:
        label = page.get_by_text("זימון לביקור רגיל", exact=True)
    return await _one(label.filter(visible=True))


async def _times(page, expected):
    wrap = page.locator(_TIMES)
    await wrap.first.wait_for(timeout=25000)
    await site.settle(page)
    if (
        not await _one(wrap)
        or not await _doctor(page, expected)
        or not await _regular(page, final=True)
    ):
        return {"status": "unsupported_layout"}
    # Read the date and enabled labels together so they cannot span two renders.
    text, labels = await wrap.evaluate("""root => [
      root.innerText, [...root.querySelectorAll('button')].filter(el =>
        el.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
        !el.closest(':disabled,[aria-disabled=true],[aria-hidden=true],[inert],[hidden],'+
                    '[aria-busy=true],form,[role=dialog]')).map(el => el.innerText.trim())
    ]""")
    dates = actions._DATE.findall(text)
    times = sorted({label for label in labels if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", label)})
    if (
        "למועד הקרוב ביותר" not in text
        or len(dates) != 1
        or not actions._DAY.search(text)
        or not times
        or not await _regular(page, final=True)
        or not await _doctor(page, expected)
    ):
        return {"status": "unsupported_layout"}
    return {"status": "ok", "date": actions._date(dates[0]), "times": times, "visit_type": "במרפאה"}


async def _lookup(page, key, expected, verified):
    await page.goto(
        directory._INFO + "?ItemKeyIndex=" + key, wait_until="domcontentloaded", timeout=30000
    )
    link = page.locator("a.showSearch:visible").filter(has_text=online._exact("זימון תור"))
    await link.first.wait_for(timeout=15000)
    url = urlsplit(page.url)
    if (
        not page.url.startswith(directory._INFO)
        or url.path != urlsplit(directory._INFO).path
        or parse_qs(url.query).get("ItemKeyIndex") != [key]
        or not await _one(link)
    ):
        return {"status": "unsupported_layout"}
    target = await link.get_attribute("href") or ""
    if not target.startswith("https://mc.maccabi4u.co.il/"):
        return {"status": "unsupported_layout"}
    await page.goto(target, wait_until="domcontentloaded", timeout=30000)
    await page.locator(_NAME).first.wait_for(timeout=18000)
    if not await _doctor(page, expected):
        return {"status": "doctor_unverified"}
    if not await verified():
        return {"status": "profile_unverified"}
    radios = page.locator(_RADIO)
    if await radios.count():
        normal = radios.filter(has_text=online._exact(_REGULAR))
        if not await _one(normal) or not await normal.is_enabled():
            return {"status": "regular_visit_unavailable"}
        if await normal.get_attribute("aria-checked") == "false":
            await online._click(page, normal)
    if not await _regular(page):
        return {"status": "regular_visit_unavailable"}
    proceed = page.get_by_role("button", name=_CONTINUE, exact=True)
    await proceed.first.wait_for(timeout=10000)
    if (
        not await _one(proceed)
        or not await proceed.is_enabled()
        or not await proceed.evaluate("el => el.tagName === 'BUTTON'")
        or not await _doctor(page, expected)
        or not await _regular(page)
    ):
        return {"status": "unsupported_layout"}
    if not await verified():
        return {"status": "profile_unverified"}
    await online._click(page, proceed)
    return await _times(page, expected)


async def clinic_slots(session, doctor_key: str, doctor: str) -> dict:
    """Accept only the public directory key and exact Hebrew physician name."""
    expected = _name(doctor)
    if (
        not expected
        or not isinstance(doctor_key, str)
        or not re.fullmatch("[0-9a-fA-F]{32,256}", doctor_key)
    ):
        return {"status": "invalid_input"}
    if not session.dashboard:
        return {"status": "unsupported_layout"}
    owner, profile = session.page, session.profile
    account = dict(session.account or {})

    async def verified():
        return await reports._verified(session, owner, account, profile)

    page = None
    try:
        async with asyncio.timeout(110):
            if not await verified():
                return {"status": "profile_unverified"}
            page = await owner.context.new_page()
            page.set_default_timeout(6000)
            result = await _lookup(page, doctor_key, expected, verified)
            if not await verified():
                return {"status": "profile_unverified"}
            return result
    except Exception:  # noqa: BLE001 - keep all URLs, session and browser details private.
        return {"status": "read_failed"}
    finally:
        if page:
            with suppress(Exception):
                async with asyncio.timeout(5):
                    await page.close()
