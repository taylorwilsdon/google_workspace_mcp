"""Tests for formula-aware sheet reads."""

import re
from unittest.mock import Mock

import pytest

from gsheets.sheets_tools import read_sheet_values


def _unwrap(tool):
    """Peel FastMCP/auth wrappers so unit tests can pass a mock service."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _create_mock_service(*responses_or_errors):
    """Create a Sheets service mock for sequential values.get responses."""
    mock_service = Mock()
    mock_service.spreadsheets().values().get().execute = Mock(
        side_effect=list(responses_or_errors)
    )
    return mock_service


async def _call_read_sheet_values(service, **overrides):
    """Call the undecorated implementation to keep auth out of unit tests."""
    kwargs = {
        "service": service,
        "user_google_email": "user@example.com",
        "spreadsheet_id": "spreadsheet-123",
        "range_name": "Sheet1!A1:A1",
        **overrides,
    }
    return await _unwrap(read_sheet_values)(**kwargs)


@pytest.mark.asyncio
async def test_read_sheet_values_surfaces_formulas_when_display_values_are_blank():
    service = _create_mock_service(
        {"range": "Sheet1!A1:A1", "values": []},
        {"range": "Sheet1!A1:A1", "values": [['=IF(TRUE, "", "")']]},
    )

    result = await _call_read_sheet_values(service, include_formulas=True)

    assert "No data found" not in result
    assert "The range contains formula cells." in result
    assert "Formula cells in range 'Sheet1!A1:A1':" in result
    assert '- Sheet1!A1: =IF(TRUE, "", "")' in result


@pytest.mark.asyncio
async def test_read_sheet_values_tolerates_formula_fetch_failures():
    service = _create_mock_service(
        {"range": "Sheet1!A1:A1", "values": [["1"]]},
        RuntimeError("formula fetch failed"),
    )

    result = await _call_read_sheet_values(service, include_formulas=True)

    assert "Successfully read 1 rows" in result
    assert "\n1\t1" in result
    assert "Formula cells in range" not in result


@pytest.mark.asyncio
async def test_read_sheet_values_reports_a_skipped_grid_metadata_read():
    rows = [["x"] * 26 for _ in range(200)]
    service = _create_mock_service({"range": "Sheet1!A1:Z200", "values": rows})

    result = await _call_read_sheet_values(
        service,
        range_name="Sheet1!A1:Z200",
        include_hyperlinks=True,
        include_notes=True,
    )

    assert (
        "Not read for range 'Sheet1!A1:Z200' (hyperlinks, cell notes): "
        "pass a range of at most 5000 cells."
    ) in result
    assert result.count("Not read") == 1
    service.spreadsheets().get().execute.assert_not_called()


@pytest.mark.asyncio
async def test_read_sheet_values_reports_a_failed_grid_metadata_read():
    service = _create_mock_service({"range": "Sheet1!A1:A1", "values": [["1"]]})
    service.spreadsheets().get().execute = Mock(side_effect=OSError("ssl reset"))

    result = await _call_read_sheet_values(service, include_smart_chips=True)

    assert "\n1\t1" in result
    assert "Not read for range 'Sheet1!A1' (smart chips): the request failed." in result


@pytest.mark.asyncio
async def test_read_sheet_values_reports_an_unlocated_grid_metadata_range():
    service = _create_mock_service({"range": "Sheet1!1:3", "values": [["1"]]})

    result = await _call_read_sheet_values(
        service, range_name="Sheet1!1:3", include_notes=True
    )

    assert (
        "Not read for range 'Sheet1!1:3' (cell notes): "
        "the populated cells could not be located."
    ) in result
    service.spreadsheets().get().execute.assert_not_called()


@pytest.mark.asyncio
async def test_read_sheet_values_stays_quiet_about_metadata_not_requested():
    rows = [["x"] * 26 for _ in range(200)]
    service = _create_mock_service({"range": "Sheet1!A1:Z200", "values": rows})

    result = await _call_read_sheet_values(service, range_name="Sheet1!A1:Z200")

    assert "Not read" not in result


@pytest.mark.asyncio
async def test_read_sheet_values_renders_all_fetched_rows():
    # Regression: the formatter used to cap the display at 50 rows, silently
    # discarding data the caller fetched via range_name.
    rows = [[str(i)] for i in range(1, 121)]
    service = _create_mock_service({"range": "Sheet1!A1:A120", "values": rows})

    result = await _call_read_sheet_values(service)

    assert "Successfully read 120 rows" in result
    # Every fetched row must be rendered, not just the endpoints.
    lines = result.split("\n")
    for i in range(1, 121):
        assert f"{i}\t{i}" in lines
    assert len([line for line in lines if "\t" in line]) == 120
    assert "more rows" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested_range", "expected_range"),
    [
        ("A:Z", "A1:Z1000"),
        ("Sheet1!A:B", "Sheet1!A1:B1000"),
        ("Sheet1!A1:A5000", "Sheet1!A1:A1000"),
        ("'My Custom Sheet'", "'My Custom Sheet'!1:1000"),
    ],
)
async def test_read_sheet_values_clamps_range_before_api_call(
    requested_range, expected_range
):
    rows = [[str(i)] for i in range(1, 51)]
    get_mock = Mock(
        return_value=Mock(
            execute=Mock(return_value={"range": expected_range, "values": rows})
        )
    )
    service = Mock()
    service.spreadsheets().values().get = get_mock

    result = await _unwrap(read_sheet_values)(
        service=service,
        user_google_email="user@example.com",
        spreadsheet_id="spreadsheet-123",
        range_name=requested_range,
    )

    get_mock.assert_called_once_with(
        spreadsheetId="spreadsheet-123", range=expected_range
    )
    assert "Successfully read 50 rows" in result
    assert f"clamped to '{expected_range}'" in result
    assert "max 1000 rows" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("range_name", ["MyNamedRange", "Sheet1"])
async def test_read_sheet_values_preserves_ambiguous_bare_range(range_name):
    get_mock = Mock(
        return_value=Mock(
            execute=Mock(return_value={"range": "Sheet1!A1:A1", "values": [["value"]]})
        )
    )
    service = Mock()
    service.spreadsheets().values().get = get_mock

    result = await _unwrap(read_sheet_values)(
        service=service,
        user_google_email="user@example.com",
        spreadsheet_id="spreadsheet-123",
        range_name=range_name,
    )

    get_mock.assert_called_once_with(spreadsheetId="spreadsheet-123", range=range_name)
    assert "Successfully read 1 rows" in result
    assert "was clamped" not in result


@pytest.mark.asyncio
async def test_read_sheet_values_numbers_rows_from_the_sheet():
    service = _create_mock_service(
        {
            "range": "Sheet1!C41:G700",
            "values": [["Name", "Score", ""], [], ["Ann", "", "3"]],
        }
    )

    result = await _call_read_sheet_values(service, range_name="Sheet1!C41:G700")

    assert result.split("\n")[1:] == [
        "Each line: sheet row number, then tab-separated cells from column C.",
        "41\tName\tScore",
        "42",
        "43\tAnn\t\t3",
    ]
    assert "Row " not in result
    assert "['" not in result


@pytest.mark.asyncio
async def test_read_sheet_values_escapes_tabs_and_line_breaks_in_cells():
    service = _create_mock_service(
        {
            "range": "'My Sheet'!A1:C1",
            "values": [["two\nlines", "a\tb\r\nc", "C:\\new\\n"]],
        }
    )

    result = await _call_read_sheet_values(service)

    legend, row = result.split("\n")[1:]
    assert legend == (
        "Each line: sheet row number, then tab-separated cells from column A."
        " Tabs, line breaks and backslashes inside a cell are shown as \\t, \\n,"
        " \\r and \\\\."
    )
    # A literal backslash is doubled, so a real line break (\n) and the
    # characters backslash-n (\\n) stay distinguishable.
    assert row == "1\ttwo\\nlines\ta\\tb\\r\\nc\tC:\\\\new\\\\n"


@pytest.mark.asyncio
async def test_read_sheet_values_escaped_cells_decode_to_the_original():
    cells = ["two\nlines", "a\tb\r\nc", "C:\\new\\n", "\\\\\n", "plain"]
    service = _create_mock_service({"range": "Sheet1!A1:E1", "values": [cells]})

    result = await _call_read_sheet_values(service)

    decode = {"\\": "\\", "t": "\t", "n": "\n", "r": "\r"}
    decoded = [
        re.sub(r"\\(.)", lambda m: decode[m.group(1)], cell)
        for cell in result.split("\n")[2].split("\t")[1:]
    ]
    assert decoded == cells


@pytest.mark.asyncio
@pytest.mark.parametrize("range_name", ["Totals", "Sales_Q1"])
async def test_read_sheet_values_falls_back_to_range_relative_numbers(range_name):
    service = _create_mock_service({"values": [["x"], ["y"]]})

    result = await _call_read_sheet_values(service, range_name=range_name)

    assert result.split("\n")[1:] == [
        "Each line: row number within the range, then tab-separated cells.",
        "1\tx",
        "2\ty",
    ]
