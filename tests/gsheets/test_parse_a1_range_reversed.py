"""A1 ranges written end-first describe the same cells as start-first ones.

Google Sheets reads "C5:A1" as "A1:C5". A GridRange whose start index is past
its end index is refused by the API, so _parse_a1_range orders the bounds.
"""

from gsheets.sheets_helpers import _parse_a1_range

SHEETS = [{"properties": {"sheetId": 7, "title": "Data"}}]

A1_C5 = {
    "sheetId": 7,
    "startRowIndex": 0,
    "endRowIndex": 5,
    "startColumnIndex": 0,
    "endColumnIndex": 3,
}


def test_reversed_range_matches_the_forward_range() -> None:
    assert _parse_a1_range("Data!C5:A1", SHEETS) == A1_C5
    assert _parse_a1_range("Data!A1:C5", SHEETS) == A1_C5


def test_range_reversed_on_one_axis_only() -> None:
    assert _parse_a1_range("Data!A5:C1", SHEETS) == A1_C5
    assert _parse_a1_range("Data!C1:A5", SHEETS) == A1_C5


def test_reversed_whole_rows_and_columns() -> None:
    assert _parse_a1_range("Data!5:1", SHEETS) == {
        "sheetId": 7,
        "startRowIndex": 0,
        "endRowIndex": 5,
    }
    assert _parse_a1_range("Data!C:A", SHEETS) == {
        "sheetId": 7,
        "startColumnIndex": 0,
        "endColumnIndex": 3,
    }
