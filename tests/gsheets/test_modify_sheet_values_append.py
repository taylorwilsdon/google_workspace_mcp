"""Unit tests for the append mode of modify_sheet_values."""

from typing import Any, Callable
from unittest.mock import AsyncMock, Mock

import pytest

from core.utils import UserInputError
from gsheets import sheets_tools
from gsheets.sheets_tools import modify_sheet_values

EMAIL = "user@example.com"


def _unwrap(tool: Any) -> Callable[..., Any]:
    """Peel FastMCP/auth wrappers so unit tests can pass a mock service."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _append_service(updates: dict[str, Any]) -> Mock:
    service = Mock()
    service.spreadsheets().values().append().execute = Mock(
        return_value={"updates": updates}
    )
    return service


@pytest.mark.asyncio
async def test_append_uses_values_append_and_reports_written_range() -> None:
    service = _append_service(
        {
            "updatedRange": "Sheet1!A5:B5",
            "updatedRows": 1,
            "updatedColumns": 2,
            "updatedCells": 2,
            "updatedData": {"values": [["a", "1"]]},
        }
    )

    out = await _unwrap(modify_sheet_values)(
        service,
        EMAIL,
        spreadsheet_id="s",
        range_name="Sheet1!A:B",
        values='[["a", 1]]',
        value_input_option="RAW",
        append=True,
    )

    assert "Successfully appended to 'Sheet1!A5:B5'" in out
    assert "Updated: 2 cells, 1 rows, 2 columns." in out
    values_api = service.spreadsheets().values()
    kwargs = values_api.append.call_args.kwargs
    assert kwargs["range"] == "Sheet1!A:B"
    assert kwargs["insertDataOption"] == "INSERT_ROWS"
    assert kwargs["valueInputOption"] == "RAW"
    assert kwargs["includeValuesInResponse"] is True
    assert kwargs["body"] == {"values": [["a", 1]]}
    values_api.update.assert_not_called()


@pytest.mark.asyncio
async def test_append_reports_sheets_errors_in_appended_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _append_service(
        {
            "updatedRange": "Sheet1!A7:B7",
            "updatedRows": 1,
            "updatedColumns": 2,
            "updatedCells": 2,
            "updatedData": {"values": [["a", "#REF!"]]},
        }
    )
    fetch_errors = AsyncMock(return_value=[{"cell": "B7", "message": "bad ref"}])
    monkeypatch.setattr(sheets_tools, "_fetch_detailed_sheet_errors", fetch_errors)

    out = await _unwrap(modify_sheet_values)(
        service,
        EMAIL,
        spreadsheet_id="s",
        range_name="Sheet1!A:B",
        values=[["a", "=A0"]],
        append=True,
    )

    assert fetch_errors.call_args.args[2] == "Sheet1!A7:B7"
    assert "B7: bad ref" in out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [{"clear_values": True}, {"chips": "a@example.com"}, {"source_range": "B1"}],
)
async def test_append_rejects_non_write_modes(mode: dict[str, Any]) -> None:
    service = Mock()
    with pytest.raises(UserInputError, match="append"):
        await _unwrap(modify_sheet_values)(
            service,
            EMAIL,
            spreadsheet_id="s",
            range_name="A1",
            append=True,
            **mode,
        )
    service.spreadsheets.assert_not_called()
