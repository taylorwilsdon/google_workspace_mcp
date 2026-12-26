"""Without a sheet name, sheet tools target the first visible sheet, as A1 notation does."""

from unittest.mock import Mock

import pytest

from gsheets.sheets_helpers import _insert_cell_comment
from gsheets.sheets_tools import (
    format_sheet_range,
    manage_conditional_formatting,
    manage_named_range,
    modify_sheet_values,
    resize_sheet_dimensions,
)

HIDDEN_ID = 7
VISIBLE_ID = 42


def _unwrap(tool):
    """Peel FastMCP/auth wrappers so unit tests can pass a mock service."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _rule(sheet_id):
    return {
        "ranges": [{"sheetId": sheet_id}],
        "booleanRule": {
            "condition": {"type": "NOT_BLANK"},
            "format": {"backgroundColor": {"red": 1}},
        },
    }


def _service():
    """Mock a spreadsheet whose first sheet is hidden, honoring the hidden field mask."""
    service = Mock()
    spreadsheets = service.spreadsheets.return_value

    def get(**kwargs):
        sheets = [
            {
                "properties": {"sheetId": HIDDEN_ID, "title": "Archive"},
                "conditionalFormats": [_rule(HIDDEN_ID)],
            },
            {
                "properties": {"sheetId": VISIBLE_ID, "title": "Data"},
                "conditionalFormats": [_rule(VISIBLE_ID)],
            },
        ]
        if "hidden" in kwargs["fields"]:
            sheets[0]["properties"]["hidden"] = True
        named_ranges = [{"namedRangeId": "nr1", "name": "Total", "range": {}}]
        request = Mock()
        request.execute.return_value = {"sheets": sheets, "namedRanges": named_ranges}
        return request

    spreadsheets.get.side_effect = get
    spreadsheets.batchUpdate.return_value.execute.return_value = {
        "replies": [{"insertComment": {"commentThread": {"commentId": "c1"}}}]
    }
    return service


def _sheet_ids(node):
    """Collect every sheetId in a batchUpdate body."""
    if isinstance(node, dict):
        own = {node["sheetId"]} if "sheetId" in node else set()
        return own.union(*(_sheet_ids(value) for value in node.values()))
    if isinstance(node, list):
        return set().union(*(_sheet_ids(item) for item in node))
    return set()


def _written_sheet_ids(service):
    batch_update = service.spreadsheets.return_value.batchUpdate
    batch_update.assert_called_once()
    return _sheet_ids(batch_update.call_args.kwargs["body"])


CALLS = [
    pytest.param(
        format_sheet_range, {"range_name": "A1:B2", "bold": True}, id="format"
    ),
    pytest.param(
        modify_sheet_values, {"range_name": "A1", "chips": "a@example.com"}, id="chips"
    ),
    pytest.param(
        manage_conditional_formatting,
        {
            "action": "add",
            "range_name": "A1:A9",
            "condition_type": "BLANK",
            "background_color": "#FF0000",
        },
        id="conditional-add",
    ),
    pytest.param(
        manage_conditional_formatting,
        {"action": "update", "rule_index": 0, "background_color": "#FF0000"},
        id="conditional-update",
    ),
    pytest.param(
        manage_conditional_formatting,
        {"action": "delete", "rule_index": 0},
        id="conditional-delete",
    ),
    pytest.param(
        resize_sheet_dimensions, {"delete_rows": [2]}, id="resize-delete-rows"
    ),
    pytest.param(
        manage_named_range,
        {"action": "create", "name": "Costs", "range_name": "A1:A9"},
        id="named-range-create",
    ),
    pytest.param(
        manage_named_range,
        {"action": "update", "name": "Total", "new_range": "A1:A9"},
        id="named-range-update",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, kwargs", CALLS)
async def test_default_sheet_is_the_first_visible_one(tool, kwargs):
    service = _service()

    await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        spreadsheet_id="sheet123",
        **kwargs,
    )

    assert _written_sheet_ids(service) == {VISIBLE_ID}


@pytest.mark.asyncio
async def test_cell_comment_defaults_to_the_first_visible_sheet():
    service = _service()

    await _insert_cell_comment(service, "sheet123", "B2", "Check this")

    assert _written_sheet_ids(service) == {VISIBLE_ID}


@pytest.mark.asyncio
async def test_hidden_sheet_can_still_be_named():
    service = _service()

    await _unwrap(format_sheet_range)(
        service=service,
        user_google_email="user@example.com",
        spreadsheet_id="sheet123",
        range_name="Archive!A1:B2",
        bold=True,
    )

    assert _written_sheet_ids(service) == {HIDDEN_ID}
