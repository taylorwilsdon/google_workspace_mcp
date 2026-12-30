"""
Unit tests for Google Sheets helper utilities.
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

import pytest

from core.utils import UserInputError
from gsheets.sheets_helpers import (
    _build_boolean_rule,
    _clamp_a1_read_rows,
    _column_to_index,
    _grid_range_to_a1,
    _parse_a1_part,
    _quote_sheet_title_for_a1,
    _split_sheet_and_range,
)


def test_column_to_index_valid_letters():
    assert _column_to_index("A") == 0
    assert _column_to_index("B") == 1
    assert _column_to_index("Z") == 25
    assert _column_to_index("AA") == 26
    assert _column_to_index("AL") == 37


def test_column_to_index_rejects_empty_and_non_letters():
    assert _column_to_index("") is None
    assert _column_to_index("A1") is None
    assert _column_to_index("B2") is None
    assert _column_to_index("A:B") is None
    assert _column_to_index("Sheet1") is None
    assert _column_to_index("5") is None
    assert _column_to_index("A$B") is None


def test_column_to_index_rejects_trailing_whitespace():
    """Regex anchors alone allow a trailing newline; fullmatch must reject it."""
    assert _column_to_index("A\n") is None
    assert _column_to_index("AA\n") is None
    assert _column_to_index("A ") is None
    assert _column_to_index("\nA") is None


def test_parse_a1_part_rejects_trailing_newline():
    assert _parse_a1_part("B2") == (1, 1)
    with pytest.raises(UserInputError, match="Invalid A1 range part"):
        _parse_a1_part("B2\n")


def test_quote_sheet_title_quotes_titles_with_trailing_newline():
    assert _quote_sheet_title_for_a1("Sheet1") == "Sheet1"
    assert _quote_sheet_title_for_a1("Sheet1\n") == "'Sheet1\n'"


@pytest.mark.parametrize("condition_type", ["NUMBER_BETWEEN", "NUMBER_NOT_BETWEEN"])
def test_build_boolean_rule_accepts_number_ranges(condition_type: str) -> None:
    rule, normalized = _build_boolean_rule(
        [{"sheetId": 0}], condition_type, [1, 10], "#FF0000", None
    )
    assert normalized == condition_type
    assert rule["booleanRule"]["condition"] == {
        "type": condition_type,
        "values": [{"userEnteredValue": "1"}, {"userEnteredValue": "10"}],
    }


@pytest.mark.parametrize(
    ("range_name", "expected"),
    [
        ("A1:B10", "A1:B10"),
        ("A1:Z1000", "A1:Z1000"),
        ("Sheet1!A500:A600", "Sheet1!A500:A600"),
    ],
)
def test_clamp_a1_read_rows_leaves_in_budget_ranges_unchanged(range_name, expected):
    clamped, note = _clamp_a1_read_rows(range_name)
    assert clamped == expected
    assert note is None


@pytest.mark.parametrize(
    ("range_name", "expected"),
    [
        ("A:Z", "A1:Z1000"),
        ("A1:Z", "A1:Z1000"),
        ("Sheet1!A1:Z5000", "Sheet1!A1:Z1000"),
        ("'My Sheet'!A100:Z", "'My Sheet'!A100:Z1099"),
        ("'My Sheet'", "'My Sheet'!1:1000"),
        ("'O''Brien'", "'O''Brien'!1:1000"),
        ("1:5000", "1:1000"),
        ("AA10:ZZ2000", "AA10:ZZ1009"),
    ],
)
def test_clamp_a1_read_rows_closes_open_or_oversized_ranges(range_name, expected):
    clamped, note = _clamp_a1_read_rows(range_name)
    assert clamped == expected
    assert note is not None
    assert range_name in note
    assert expected in note
    assert "max 1000 rows" in note


def test_clamp_a1_read_rows_respects_custom_max():
    clamped, note = _clamp_a1_read_rows("Sheet1!A1:Z500", max_rows=50)
    assert clamped == "Sheet1!A1:Z50"
    assert note is not None
    assert "max 50 rows" in note


def test_clamp_a1_read_rows_passes_through_named_ranges():
    # A bare sheet title is indistinguishable from a named range without
    # spreadsheet metadata, so it must also be preserved.
    for range_name in ("MyNamedRange", "Sheet1", "Sheet1!SalesData"):
        clamped, note = _clamp_a1_read_rows(range_name)
        assert clamped == range_name
        assert note is None


@pytest.mark.parametrize(
    ("grid_range", "expected"),
    [
        (
            {"sheetId": 0, "endRowIndex": 3, "endColumnIndex": 2},
            "Sheet1!A1:B3",
        ),
        ({"sheetId": 0, "endColumnIndex": 2}, "Sheet1!A:B"),
        ({"sheetId": 0, "endRowIndex": 3}, "Sheet1!1:3"),
        (
            {
                "sheetId": 0,
                "startColumnIndex": 1,
                "endRowIndex": 1,
                "endColumnIndex": 2,
            },
            "Sheet1!B1",
        ),
    ],
)
def test_grid_range_to_a1_defaults_omitted_starts_to_zero_when_end_exists(
    grid_range: dict[str, int], expected: str
) -> None:
    assert _grid_range_to_a1(grid_range, {0: "Sheet1"}) == expected


@pytest.mark.parametrize(
    "grid_range, title, expected",
    [
        (
            {"sheetId": 0, "endRowIndex": 2, "endColumnIndex": 2},
            "My Sheet",
            "'My Sheet'!A1:B2",
        ),
        ({"sheetId": 0}, "My Sheet", "'My Sheet'"),
        ({"sheetId": 0, "endRowIndex": 1, "endColumnIndex": 1}, "It's", "'It''s'!A1"),
    ],
)
def test_grid_range_to_a1_quotes_sheet_titles_that_need_it(
    grid_range: dict[str, int], title: str, expected: str
) -> None:
    assert _grid_range_to_a1(grid_range, {0: title}) == expected


@pytest.mark.parametrize(
    "range_name, expected",
    [
        ("Sheet1!A1:B2", ("Sheet1", "A1:B2")),
        ("'My Sheet'!$A$1:$B$10", ("My Sheet", "$A$1:$B$10")),
        ("'Don''t'!A1", ("Don't", "A1")),
        ("'a''!b'!A1:B2", ("a'!b", "A1:B2")),
        ("'It''s''!'!C3", ("It's'!", "C3")),
        ("'!'!A1", ("!", "A1")),
        ("'Jon's_Data'!A1:D5", ("Jon's_Data", "A1:D5")),
        ("'Jon's!Data'!A1:B2", ("Jon's!Data", "A1:B2")),
        ("'Jons''!A1", ("Jons'", "A1")),
        ("A1:B2", (None, "A1:B2")),
    ],
)
def test_split_sheet_and_range_handles_quotes_in_titles(
    range_name: str, expected: tuple[str | None, str]
) -> None:
    assert _split_sheet_and_range(range_name) == expected


def test_clamp_a1_read_rows_keeps_title_with_escaped_quote_before_bang() -> None:
    clamped, note = _clamp_a1_read_rows("'a''!b'!A:B", max_rows=10)
    assert clamped == "'a''!b'!A1:B10"
    assert note is not None
