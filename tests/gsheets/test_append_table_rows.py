"""Tests for append_table_rows."""

from unittest.mock import Mock

import pytest

from gsheets.sheets_tools import append_table_rows


def _create_mock_service() -> Mock:
    mock_service = Mock()
    mock_service.spreadsheets().get().execute = Mock(
        return_value={
            "sheets": [{"properties": {"sheetId": 7}, "tables": [{"tableId": "t1"}]}]
        }
    )
    mock_service.spreadsheets().batchUpdate().execute = Mock(return_value={})
    return mock_service


async def _call_append_table_rows(
    service: Mock, values: str | list[list[str | int | None]]
) -> str:
    """Call the undecorated implementation to keep auth out of unit tests."""
    impl = append_table_rows.__wrapped__.__wrapped__
    return await impl(
        service=service,
        user_google_email="user@example.com",
        spreadsheet_id="spreadsheet-123",
        table_id="t1",
        values=values,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("values", [[["Ada", None, 42]], '[["Ada", null, 42]]'])
async def test_append_table_rows_leaves_null_cells_empty(
    values: str | list[list[str | int | None]],
) -> None:
    service = _create_mock_service()

    await _call_append_table_rows(service, values)

    request_body = service.spreadsheets().batchUpdate.call_args.kwargs["body"]
    cells = request_body["requests"][0]["appendCells"]["rows"][0]["values"]
    assert cells == [
        {"userEnteredValue": {"stringValue": "Ada"}},
        {},
        {"userEnteredValue": {"numberValue": 42}},
    ]
