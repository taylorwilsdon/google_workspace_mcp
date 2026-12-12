"""Tests for the calendar event resource, prepare_meeting prompt and completions."""

from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp import Client

import gcalendar.calendar_resources as calendar_resources
from core.server import server
from gcalendar.calendar_helpers import (
    complete_calendar_ids,
    complete_upcoming_event_ids,
)


@pytest.mark.asyncio
async def test_event_resource_decodes_calendar_ids(monkeypatch):
    get_events = AsyncMock(return_value="Event: Standup")
    monkeypatch.setattr(calendar_resources, "get_events", get_events)

    async with Client(server) as client:
        (content,) = await client.read_resource(
            "gcalendar://calendars/team%23x%40group.calendar.google.com/events/e1"
        )

    get_events.assert_awaited_once_with(
        calendar_id="team#x@group.calendar.google.com",
        event_id="e1",
        detailed=True,
        include_attachments=True,
    )
    assert content.text == "Event: Standup"


@pytest.mark.asyncio
async def test_prepare_meeting_defaults_to_primary_calendar(monkeypatch):
    get_events = AsyncMock(return_value="Event: Standup")
    monkeypatch.setattr(calendar_resources, "get_events", get_events)

    async with Client(server) as client:
        result = await client.get_prompt("prepare_meeting", {"event_id": "e1"})

    assert get_events.call_args.kwargs["calendar_id"] == "primary"
    assert result.messages[0].content.text.endswith("Event: Standup")


@pytest.mark.asyncio
async def test_calendar_id_completion_matches_id_or_name():
    service = Mock()
    service.calendarList.return_value.list.return_value.execute.return_value = {
        "items": [
            {"id": "me@example.com", "summary": "Me"},
            {"id": "c1@group.calendar.google.com", "summary": "Team Rota"},
            {"id": "c2@group.calendar.google.com", "summaryOverride": "team lunch"},
        ]
    }

    assert await complete_calendar_ids(service, "TEAM", 20) == [
        "c1@group.calendar.google.com",
        "c2@group.calendar.google.com",
    ]
    assert await complete_calendar_ids(service, "", 1) == ["me@example.com"]


@pytest.mark.asyncio
async def test_event_id_completion_lists_upcoming_matching_events():
    service = Mock()
    events_list = service.events.return_value.list
    events_list.return_value.execute.return_value = {"items": [{"id": "e1"}]}

    assert await complete_upcoming_event_ids(service, "work", "sync", 20) == ["e1"]
    kwargs = events_list.call_args.kwargs
    assert (kwargs["calendarId"], kwargs["q"], kwargs["maxResults"]) == (
        "work",
        "sync",
        20,
    )
    assert kwargs["singleEvents"] is True and kwargs["orderBy"] == "startTime"

    await complete_upcoming_event_ids(service, "work", "", 20)
    assert "q" not in events_list.call_args.kwargs
