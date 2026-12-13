"""Tests for query_freebusy output, including group expansion results."""

from typing import Any, Dict
from unittest.mock import Mock

import pytest

from gcalendar import calendar_tools


def _unwrap(tool: Any) -> Any:
    """Unwrap a FunctionTool + decorator chain to the original function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _freebusy_service(response: Dict[str, Any]) -> Mock:
    service = Mock()
    service.freebusy.return_value.query.return_value.execute = Mock(
        return_value=response
    )
    return service


async def _query(response: Dict[str, Any], calendar_ids: list[str]) -> str:
    service = _freebusy_service(response)
    result = await _unwrap(calendar_tools.query_freebusy)(
        service=service,
        user_google_email="user@example.com",
        time_min="2026-12-14T09:00:00Z",
        time_max="2026-12-14T18:00:00Z",
        calendar_ids=calendar_ids,
    )
    service.freebusy.return_value.query.assert_called_once_with(
        body={
            "timeMin": "2026-12-14T09:00:00Z",
            "timeMax": "2026-12-14T18:00:00Z",
            "items": [{"id": cal_id} for cal_id in calendar_ids],
        }
    )
    return result


@pytest.mark.asyncio
async def test_query_freebusy_reports_group_error() -> None:
    result = await _query(
        {
            "timeMin": "2026-12-14T09:00:00.000Z",
            "timeMax": "2026-12-14T18:00:00.000Z",
            "groups": {
                "team@example.com": {
                    "errors": [{"domain": "global", "reason": "groupTooBig"}]
                }
            },
        },
        ["team@example.com"],
    )

    assert "No free/busy information found" not in result
    assert "Group: team@example.com" in result
    assert "global: groupTooBig" in result


@pytest.mark.asyncio
async def test_query_freebusy_lists_group_members() -> None:
    result = await _query(
        {
            "groups": {
                "team@example.com": {
                    "calendars": ["alice@example.com", "bob@example.com"]
                }
            },
            "calendars": {
                "alice@example.com": {
                    "busy": [
                        {
                            "start": "2026-12-14T10:00:00Z",
                            "end": "2026-12-14T11:00:00Z",
                        }
                    ]
                },
                "bob@example.com": {"busy": []},
            },
        },
        ["team@example.com"],
    )

    assert "Group: team@example.com" in result
    assert "Members: alice@example.com, bob@example.com" in result
    assert "Calendar: alice@example.com" in result
    assert "2026-12-14T10:00:00Z to 2026-12-14T11:00:00Z" in result


@pytest.mark.asyncio
async def test_query_freebusy_group_without_members() -> None:
    result = await _query(
        {"groups": {"team@example.com": {"calendars": []}}},
        ["team@example.com"],
    )

    assert "Group: team@example.com\n  Members: none" in result


@pytest.mark.asyncio
async def test_query_freebusy_reports_calendar_error() -> None:
    result = await _query(
        {
            "calendars": {
                "missing@example.com": {
                    "errors": [{"domain": "calendar", "reason": "notFound"}]
                }
            }
        },
        ["missing@example.com"],
    )

    assert (
        "Calendar: missing@example.com\n  Errors:\n    - calendar: notFound" in result
    )
    assert "Status:" not in result


@pytest.mark.asyncio
async def test_query_freebusy_without_groups_is_unchanged() -> None:
    result = await _query(
        {"calendars": {"primary": {"busy": []}}},
        ["primary"],
    )

    assert "Calendar: primary" in result
    assert "Status: Free (no busy periods)" in result
    assert "Group:" not in result


@pytest.mark.asyncio
async def test_query_freebusy_empty_response() -> None:
    result = await _query({}, ["primary"])

    assert "No free/busy information found" in result
