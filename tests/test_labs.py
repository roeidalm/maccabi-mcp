import json

import pytest

from maccabi_mcp.labs import search_labs


def test_find_latest_test_across_pages_without_leaking_unrelated_fields():
    page = """
    <table>
      <tr><th>שם הבדיקה</th><th>תאריך הבדיקה</th><th>ערך</th>
          <th>יחידות מידה</th><th>טווח ערכים</th><th>רופא מפנה</th></tr>
      <tr><td><a>Vitamin B-12</a></td><td>28.05.2024</td><td>199.00</td>
          <td>pmol/L</td><td>100–350</td><td>Excluded field</td></tr>
      <tr><td>Vitamin D</td><td>17/06/2026</td><td>Unrelated</td>
          <td>nmol/L</td><td>10–100</td><td>Excluded field</td></tr>
    </table>
    """
    later_page = """
    <table>
      <tr><td data-title="שם בדיקה">B12</td><td data-label="תאריך">2/1/2025 08:45</td>
          <td data-title="תוצאה">&lt;100</td><td data-title="יחידה">pmol/L</td></tr>
    </table>
    """
    result = search_labs("וִיטָמִין B12", pages=[page, later_page], limit=1, include_values=True)
    assert result["count"] == 2
    assert result["truncated"] is True
    assert (
        result["latest"]
        == result["matches"][0]
        == {
            "date": "2025-01-02",
            "name": "B12",
            "value": "<100",
            "unit": "pmol/L",
            "reference_range": None,
            "source": "portal_pages",
        }
    )
    assert "Excluded field" not in str(result)
    assert "Unrelated" not in str(result)
    first = search_labs("b12", pages=[page, later_page], date_to="2024-05-28", include_values=True)
    assert first["latest"]["value"] == "199.00"
    assert first["latest"]["reference_range"] == "100–350"


def test_labelled_detail_date_and_aria_grid():
    html = """
    <h2>תאריך הבדיקה: 29/02/2024</h2>
    <div role="grid">
      <div role="row"><div role="columnheader">שם הבדיקה</div><div role="columnheader">תוצאה</div></div>
      <div role="row"><div role="rowheader">Hemoglobin A1c</div><div role="gridcell">5.5%</div></div>
      <div role="row" hidden><div role="cell">Hb</div><div role="cell">Private</div></div>
    </div>"""
    assert search_labs("המוגלובין", pages=[html])["status"] == "no_match"
    latest = search_labs("hba1c", pages=[html], include_values=True)["latest"]
    assert latest["date"] == "2024-02-29"
    assert latest["value"] == "5.5%"


@pytest.mark.parametrize("label", ["עדכון אחרון 01/02/2025", "תאריך בדיקה 31/02/2024", ""])
def test_unrelated_page_dates_are_not_test_dates(label):
    html = f"""<header>{label}</header>
        <table><tr><th>בדיקה</th><th>תוצאה</th></tr>
        <tr><td>Ferritin</td><td>123</td></tr></table>"""
    result = search_labs("פריטין", pages=[html])
    assert result["status"] == "no_readable_rows"
    assert result["skipped_rows"] == 1
    assert result["latest"] is None


@pytest.mark.parametrize(
    ("query", "positive", "negative"),
    [
        ("Hb", "HGB", "Hemoglobin A1c"),
        ("המוגלובין מסוכרר", "Hb-A1c", "Hb"),
        ("סוכר בדם", "Glucose (B)", "Glucose (U)"),
        ("HDL", "Cholesterol-HDL", "Non-HDL Cholesterol"),
        ("פריטין", "FERRITIN", "Fe-Iron"),
        ("TSH", "Thyroid Stimulating Hormone", "TSH Receptor Antibodies"),
        ("crp", "CRP (Quantitative)", "unrelated"),
    ],
)
def test_json_aliases_and_dates(tmp_path, query, positive, negative):
    path = tmp_path / "results.json"
    path.write_text(
        json.dumps(
            [
                {"date": "2025-04-11", "name": negative, "value": "secret"},
                {"date": "2024-12-05", "name": positive, "value": 0, "patient": "secret"},
                {"date": "2021-01-15", "name": positive, "value": "prior"},
                {"date": "2025-02-29", "name": positive, "value": "invalid"},
            ]
        ),
        encoding="utf-8",
    )
    result = search_labs(query, file=path, date_from="2024-12-05", include_values=True)
    assert result["count"] == 1
    assert result["skipped_rows"] == 1
    assert result["latest"]["value"] == "0"
    assert result["latest"]["source"] == "local_file"
    assert "secret" not in str(result)


def test_utf8_csv_and_inclusive_bounds(tmp_path):
    path = tmp_path / "results.csv"
    path.write_text(
        "תאריך,שם בדיקה,תוצאה,יחידות,טווח תקין\n"
        "1-2-2024,ברזל,1,unit,0-5\n"
        "20-5-2024,ברזל,2,unit,0-5\n"
        "20-6-2024,ברזל,3,unit,0-5\n",
        encoding="utf-8-sig",
    )
    result = search_labs(
        "Iron", file=path, date_from="2024-02-01", date_to="2024-05-20", include_values=True
    )
    assert [item["value"] for item in result["matches"]] == ["2", "1"]


@pytest.mark.parametrize(
    "bad_input",
    [
        {"query": "---"},
        {"query": "a" * 121},
        {"query": "T4", "limit": 0},
        {"query": "T4", "limit": 101},
        {"query": "T4", "date_from": "01/06/2024"},
        {"query": "T4", "date_to": "2026-02-29"},
        {"query": "T4", "date_to": "2025-01-01", "date_from": "2025-02-01"},
        {"query": "T4", "file": "never_open.csv", "pages": []},
    ],
)
def test_invalid_search(bad_input):
    with pytest.raises(ValueError):
        search_labs(**bad_input)


@pytest.mark.parametrize("raw", [b'{"secret":"bad format"}', b'[["secret"]]', b"\xffsecret"])
def test_malformed_file(tmp_path, raw):
    path = tmp_path / "secret.json"
    path.write_bytes(raw)
    with pytest.raises(ValueError) as error:
        search_labs("Hb", file=path)
    assert "secret" not in str(error.value)
    assert str(tmp_path) not in str(error.value)


def test_date_only_by_default_and_same_day_ties():
    html = """
    <dl><dt>שם הבדיקה</dt><dd>Glucose (B) (קוד בדיקה 2947)</dd>
        <dt>תאריך בדיקה</dt><dd>2024-05-01</dd><dt>תוצאה</dt><dd>excluded</dd></dl>
    <dl><dt>שם הבדיקה</dt><dd>Glucose</dd><dt>תאריך בדיקה</dt><dd>2024-05-01</dd>
        <dt>תוצאה</dt><dd>excluded</dd><dt>יחידות</dt><dd>excluded</dd></dl>
    """
    result = search_labs("גלוקוז", pages=[html], limit=1)
    assert result["count"] == 2
    assert result["multiple_on_latest_day"]
    assert set(result["latest"]) == {"name", "date", "source"}
    assert "excluded" not in str(result)


def test_ambiguous_columns_raise_instead_of_guessing(tmp_path):
    path = tmp_path / "data.csv"
    path.write_text("name,date,value,result\nT4,2024-01-20,1,2\n", encoding="utf-8")
    with pytest.raises(ValueError):
        search_labs("T4", file=path, include_values=True)
