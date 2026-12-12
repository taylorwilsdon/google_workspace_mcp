"""
Google Calendar MCP resources, prompts and argument completions.

None of these are tools, so they add nothing to the tool list. Reads go
through the tool they are backed by, so output and errors match the tool.
"""

import logging
from typing import Any, Dict, List, Optional

from auth.service_decorator import require_google_service
from core.completions import MAX_COMPLETION_VALUES, register_completer
from core.server import server
from core.tool_registry import backed_by_tool
from gcalendar.calendar_helpers import (
    complete_calendar_ids,
    complete_upcoming_event_ids,
    prepare_meeting_prompt,
)
from gcalendar.calendar_tools import get_events

logger = logging.getLogger(__name__)

CALENDAR_EVENT_URI = "gcalendar://calendars/{calendar_id}/events/{event_id}"


@server.resource(
    CALENDAR_EVENT_URI,
    name="calendar_event",
    title="Calendar Event",
    description=(
        "Details of a calendar event: time, location, attendees and their "
        "responses, description and attachments. Use 'primary' for the "
        "user's main calendar. Percent-encode the IDs, which can contain '#' and "
        "'@' (e.g. pt.brazilian%23holiday%40group.v.calendar.google.com)."
    ),
)
@backed_by_tool("get_events")
async def calendar_event_resource(calendar_id: str, event_id: str) -> str:
    return await get_events(
        calendar_id=calendar_id,
        event_id=event_id,
        detailed=True,
        include_attachments=True,
    )


@server.prompt(
    name="prepare_meeting",
    title="Prepare Meeting",
    description="Brief me for a calendar event: agenda, attendees, prep and questions.",
)
@backed_by_tool("get_events")
async def prepare_meeting(event_id: str, calendar_id: str = "primary") -> str:
    event_details = await calendar_event_resource(calendar_id, event_id)
    return prepare_meeting_prompt(event_details)


@require_google_service("calendar", "calendar_read")
async def _complete_calendar_id(
    service,
    value: str,
    arguments: Dict[str, Any],
    user_google_email: Optional[str] = None,
) -> List[str]:
    return await complete_calendar_ids(service, value, MAX_COMPLETION_VALUES)


@require_google_service("calendar", "calendar_read")
async def _complete_event_id(
    service,
    value: str,
    arguments: Dict[str, Any],
    user_google_email: Optional[str] = None,
) -> List[str]:
    calendar_id = arguments.get("calendar_id") or "primary"
    return await complete_upcoming_event_ids(
        service, calendar_id, value, MAX_COMPLETION_VALUES
    )


register_completer(
    [CALENDAR_EVENT_URI, "prepare_meeting"], "calendar_id", _complete_calendar_id
)
register_completer(
    [CALENDAR_EVENT_URI, "prepare_meeting"], "event_id", _complete_event_id
)
