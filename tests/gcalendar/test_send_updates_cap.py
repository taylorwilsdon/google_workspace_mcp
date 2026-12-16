"""manage_event honours WORKSPACE_MCP_CALENDAR_MAX_SEND_UPDATES."""

from typing import Any, cast
from unittest.mock import Mock

import pytest

from gcalendar.calendar_helpers import resolve_send_updates
from gcalendar.calendar_tools import manage_event

_ENV = "WORKSPACE_MCP_CALENDAR_MAX_SEND_UPDATES"


@pytest.mark.parametrize(
    ("cap", "requested", "default", "expected"),
    [
        (None, None, "all", "all"),
        (None, "externalOnly", "all", "externalOnly"),
        ("none", None, "all", "none"),
        ("none", "all", "all", "none"),
        ("externalOnly", "all", "all", "externalOnly"),
        ("externalOnly", "none", "all", "none"),
        ("all", None, "none", "none"),
    ],
)
def test_resolve_send_updates(
    monkeypatch: pytest.MonkeyPatch,
    cap: str | None,
    requested: str | None,
    default: str,
    expected: str,
) -> None:
    if cap is None:
        monkeypatch.delenv(_ENV, raising=False)
    else:
        monkeypatch.setenv(_ENV, cap)
    assert resolve_send_updates(requested, default) == expected


async def _manage(service: Mock, **kwargs: Any) -> str:
    tool = manage_event.fn if hasattr(manage_event, "fn") else manage_event
    while hasattr(tool, "__wrapped__"):
        tool = tool.__wrapped__
    return cast(str, await tool(service, "user@example.com", **kwargs))


@pytest.mark.asyncio
async def test_move_with_requested_all_is_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_ENV, "none")
    service = Mock()
    service.events.return_value.move.return_value.execute.return_value = {
        "id": "e1",
        "summary": "Planning",
        "htmlLink": "https://calendar.google.com/event?eid=e1",
    }
    await _manage(
        service,
        action="move",
        calendar_id="a@example.com",
        event_id="e1",
        destination_calendar_id="b@example.com",
        send_updates="all",
    )
    assert service.events.return_value.move.call_args.kwargs["sendUpdates"] == "none"
