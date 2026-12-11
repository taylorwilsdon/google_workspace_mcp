"""Unit tests for the append and clear_ranges modes of modify_sheet_values."""

import os
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gsheets.sheets_tools import modify_sheet_values

EMAIL = "user@example.com"


def _unwrap(tool):
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


@pytest.mark.asyncio
async def test_append_uses_values_append_and_reports_written_range():
    service = Mock()
    values_api = service.spreadsheets().values()
    values_api.append().execute = Mock(
        return_value={
            "updates": {
                "updatedRange": "Sheet1!A5:B5",
                "updatedRows": 1,
                "updatedColumns": 2,
                "updatedCells": 2,
                "updatedData": {"values": [["a", "1"]]},
            }
        }
    )

    out = await _unwrap(modify_sheet_values)(
        service,
        EMAIL,
        spreadsheet_id="s",
        range_name="Sheet1!A:B",
        values='[["a", 1]]',
        append=True,
    )

    assert "Successfully appended to 'Sheet1!A5:B5'" in out
    assert "Updated: 2 cells, 1 rows, 2 columns." in out
    kwargs = values_api.append.call_args.kwargs
    assert kwargs["range"] == "Sheet1!A:B"
    assert kwargs["insertDataOption"] == "INSERT_ROWS"
    assert kwargs["body"] == {"values": [["a", 1]]}
    values_api.update.assert_not_called()


@pytest.mark.asyncio
async def test_clear_ranges_clears_everything_in_one_call():
    service = Mock()
    values_api = service.spreadsheets().values()
    values_api.batchClear().execute = Mock(
        return_value={"clearedRanges": ["Sheet1!A2:D9", "Recap!B5"]}
    )

    out = await _unwrap(modify_sheet_values)(
        service,
        EMAIL,
        spreadsheet_id="s",
        range_name="Sheet1!A2:D",
        clear_values=True,
        clear_ranges=["Recap!B5"],
    )

    assert "Successfully cleared 2 ranges (Sheet1!A2:D9, Recap!B5)" in out
    body = values_api.batchClear.call_args.kwargs["body"]
    assert body == {"ranges": ["Sheet1!A2:D", "Recap!B5"]}
    values_api.clear.assert_not_called()


@pytest.mark.asyncio
async def test_clear_ranges_requires_clear_values():
    with pytest.raises(UserInputError, match="clear_values"):
        await _unwrap(modify_sheet_values)(
            Mock(),
            EMAIL,
            spreadsheet_id="s",
            range_name="A1",
            values=[["x"]],
            clear_ranges=["B1"],
        )


@pytest.mark.asyncio
async def test_append_rejects_clear_mode():
    with pytest.raises(UserInputError, match="append"):
        await _unwrap(modify_sheet_values)(
            Mock(),
            EMAIL,
            spreadsheet_id="s",
            range_name="A1",
            clear_values=True,
            append=True,
        )
