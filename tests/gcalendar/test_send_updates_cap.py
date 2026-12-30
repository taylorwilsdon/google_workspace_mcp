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
@pytest.mark.parametrize(
    ("action", "method", "kwargs"),
    [
        (
            "create",
            "insert",
            {
                "summary": "Planning",
                "start_time": "2027-01-05T10:00:00Z",
                "end_time": "2027-01-05T11:00:00Z",
            },
        ),
        ("update", "patch", {"event_id": "e1", "summary": "Planning"}),
        ("delete", "delete", {"event_id": "e1"}),
        (
            "move",
            "move",
            {"event_id": "e1", "destination_calendar_id": "b@example.com"},
        ),
        ("rsvp", "patch", {"event_id": "e1", "response": "accepted"}),
    ],
)
async def test_every_action_is_capped(
    monkeypatch: pytest.MonkeyPatch, action: str, method: str, kwargs: dict[str, Any]
) -> None:
    monkeypatch.setenv(_ENV, "none")
    service = Mock()
    events = service.events.return_value
    event = {
        "id": "e1",
        "summary": "Planning",
        "attendees": [{"email": "user@example.com", "self": True}],
    }
    for name in ("get", method):
        getattr(events, name).return_value.execute.return_value = event
    await _manage(service, action=action, send_updates="all", **kwargs)
    assert getattr(events, method).call_args.kwargs["sendUpdates"] == "none"
