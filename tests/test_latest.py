"""Synthetic latest-result cards only. Browser requests never reach a network."""

from datetime import date

import pytest
from playwright.async_api import Error, async_playwright

from maccabi_mcp import labs, latest


def _normalized(cards):
    rows, skipped = labs.normalized_results(cards["rows"])
    assert skipped == 0
    return rows


def test_dates_are_valid_calendar_days_and_not_in_the_future(monkeypatch):
    class FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2025, 5, 1)

    monkeypatch.setattr(latest, "date", FixedDate)
    cards = latest.normalize_latest(
        [
            {"name": "Example", "day": day}
            for day in (
                "29/02/24",
                "31/12/99",
                "01/05/2025",
                "2024-12-15",
                "29/02/23",
                "31/04/2024",
                "02/05/25",
                "01/01/2030",
                "",
            )
        ]
    )
    assert cards["pages"] == 1 and cards["truncated"] is True
    assert cards["skipped_rows"] == 5
    assert [row["date"] for row in _normalized(cards)] == [
        "2024-02-29",
        "1999-12-31",
        "2025-05-01",
        "2024-12-15",
    ]


def test_reject_identifier_like_names_and_strip_unsafe_measurement_fields():
    ident = "0" * 9
    base = {"day": "2024-01-01", "name": "Example"}
    cards = latest.normalize_latest(
        [
            {**base, "name": f"Example {ident}"},
            {**base, "name": " "},
            {**base, "name": "x" * 257},
            {**base, "value": ident, "unit": "prefix-" + ident},
            {**base, "value": "x" * 101, "unit": "x" * 101},
            {**base, "name": "A & B", "value": "<2", "unit": "<unit>"},
        ]
    )
    assert cards["skipped_rows"] == 3
    assert ident not in str(cards) and "<unit>" not in str(cards)
    assert _normalized(cards) == [
        {"name": "Example", "date": "2024-01-01"},
        {"name": "Example", "date": "2024-01-01"},
        {"name": "A & B", "date": "2024-01-01", "value": "<2", "unit": "<unit>"},
    ]


@pytest.fixture
async def page():
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(chromium_sandbox=True)
        except Error as exc:
            if "Executable doesn't exist" not in str(exc):
                raise
            browser = await pw.chromium.launch(channel="chrome", chromium_sandbox=True)
        page = await browser.new_page(service_workers="block")
        await page.route("**/*", lambda route: route.abort())
        yield page
        await browser.close()


def _panel(content):
    return f"""
      <section class="TestsResults__wrap___synthetic">
        <h1>תוצאות בדיקות</h1>
        <ul class="TestsResults__tabsWrap___synthetic">
          <li class="active"><a>תוצאות מעבדה אחרונות</a></li>
          <li><a>Other</a></li>
        </ul>
        <div class="Results__lasttests___synthetic">{content}</div>
      </section>
    """


def _row(name, content):
    return f"""
      <article class="ResultsRow__testItemLine___synthetic">
        <div class="ResultsRow__tNameNdate___synthetic">
          <span class="ResultsRow__bold500___synthetic">{name}</span>
          <span class="ResultsRow__labDate___synthetic">12/03/24</span>
        </div>
        {content}
      </article>
    """


async def test_numeric_scale_content_and_text_cards(page):
    scale = """
        <div class="ResultsRow__scalaContent___synthetic">
          <div>&lt;3.50</div><span>1</span><span>5</span><span>unit</span>
        </div>"""
    simple = """
        <div class="ResultsRow__content___synthetic"><span>U/L</span><span>2,5</span></div>"""
    text = """
        <div class="ResultsRow__content___synthetic">
          <span class="ResultRowContent__contentLtr___synthetic">Example text</span>
        </div>"""
    await page.set_content(
        _panel(_row("Alpha", scale) + _row("Beta", simple) + _row("Gamma", text))
    )
    cards = latest.normalize_latest(await page.evaluate(latest._READ_LATEST))
    assert _normalized(cards) == [
        {"name": "Alpha", "date": "2024-03-12", "value": "<3.50", "unit": "unit"},
        {"name": "Beta", "date": "2024-03-12", "value": "2,5", "unit": "U/L"},
        {"name": "Gamma", "date": "2024-03-12", "value": "Example text"},
    ]


async def test_ignore_hidden_rows_unrelated_controls_and_ambiguous_measurements(page):
    excluded = _row("Excluded", "")
    ambiguous = """
        <div class="ResultsRow__content___synthetic"><span>unit</span><span>4</span></div>
        <div class="ResultsRow__scalaContent___synthetic">
          <div>9</div><span>1</span><span>5</span><span>unit</span>
        </div>
        <button onclick="document.title='clicked'">Excluded</button>
        <input value="Excluded">"""
    content = _row("Example", ambiguous)
    for flag in ("hidden", "aria-hidden='true'", "inert", "aria-busy='true'", "style='opacity:0'"):
        content += f"<div {flag}>{excluded}</div>"
    await page.set_content(excluded + _panel(content) + f"<aside>{excluded}</aside>")
    cards = latest.normalize_latest(await page.evaluate(latest._READ_LATEST))
    assert _normalized(cards) == [{"name": "Example", "date": "2024-03-12"}]
    assert not await page.title()


async def test_only_accept_one_visible_active_lab_panel(page):
    valid = _panel(_row("Example", ""))
    for invalid in (
        valid.replace("תוצאות בדיקות", "Other"),
        valid.replace("תוצאות מעבדה אחרונות", "Other"),
        valid.replace("active", "inactive"),
        valid.replace("Results__lasttests", "Other"),
        valid + valid,
        f'<div aria-busy="true">{valid}</div>',
    ):
        await page.set_content(invalid)
        assert await page.evaluate(latest._READ_LATEST) is None


async def test_rows_inside_controls_and_hidden_name_fragments_are_not_data(page):
    excluded = _row("Excluded", "")
    content = _row("Example<span aria-hidden='true'>Excluded</span>", "")
    for tag in ("nav", "aside", "footer", "button"):
        content += f"<{tag}>{excluded}</{tag}>"
    await page.set_content(_panel(content))
    parsed = await page.evaluate(latest._READ_LATEST)
    assert "Excluded" not in str(parsed)
    cards = latest.normalize_latest(parsed)
    assert _normalized(cards) == [{"name": "Example", "date": "2024-03-12"}]
