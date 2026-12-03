"""Tests for writing non-string cells with modify_sheet_values."""

from unittest.mock import AsyncMock, Mock

import jsonschema
import pytest
from fastmcp import Client

import gsheets.sheets_tools  # noqa: F401
from auth import service_decorator
from core.server import server

CELLS = [["name", "score"], ["Ada", 42], [True, None]]
ARGUMENTS = {
    "user_google_email": "user@example.com",
    "spreadsheet_id": "sheet123",
    "range_name": "Data!A1:B3",
    "values": CELLS,
}


@pytest.mark.asyncio
async def test_published_schema_accepts_non_string_cells() -> None:
    tool = await server.get_tool("modify_sheet_values")

    jsonschema.validate(ARGUMENTS, tool.parameters)


@pytest.mark.asyncio
async def test_native_cells_reach_values_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = Mock()
    update = service.spreadsheets.return_value.values.return_value.update
    update.return_value.execute.return_value = {"updatedCells": 6}
    monkeypatch.setattr(
        service_decorator,
        "_authenticate_service",
        AsyncMock(return_value=(service, "user@example.com")),
    )

    async with Client(server) as client:
        await client.call_tool("modify_sheet_values", ARGUMENTS)

    assert update.call_args.kwargs["body"] == {"values": CELLS}
