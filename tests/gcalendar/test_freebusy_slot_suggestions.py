"""Unit tests for meeting slot suggestions in query_freebusy."""

import datetime
import os
import sys
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gcalendar.calendar_helpers import compute_free_slots
from gcalendar.calendar_tools import query_freebusy

EMAIL = "user@example.com"
PARIS = ZoneInfo("Europe/Paris")


def _unwrap(tool):
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _at(day, hour, minute=0):
    return datetime.datetime(2026, 12, day, hour, minute, tzinfo=PARIS)


def _freebusy_service(calendars):
    service = Mock()
    service.freebusy().query().execute = Mock(
        return_value={
            "timeMin": "2026-12-01T00:00:00Z",
            "timeMax": "2026-12-02T00:00:00Z",
            "calendars": calendars,
        }
    )
    service.settings().get().execute = Mock(return_value={"value": "Europe/Paris"})
    return service


def test_slots_skip_busy_periods_and_weekends():
    # Friday 4 December: busy 09:00-10:15, then the weekend.
    slots = compute_free_slots(
        [(_at(4, 9), _at(4, 10, 15))],
        _at(4, 0),
        _at(7, 0),
        PARIS,
        datetime.time(9),
        datetime.time(12),
        include_weekends=False,
        duration=datetime.timedelta(minutes=60),
        step_minutes=30,
        max_slots=10,
    )
    assert slots == [(_at(4, 10, 30), _at(4, 11, 30))]


def test_slots_do_not_overlap_and_respect_max():
    slots = compute_free_slots(
        [],
        _at(5, 0),
        _at(7, 0),
        PARIS,
        datetime.time(9),
        datetime.time(11),
        include_weekends=True,
        duration=datetime.timedelta(minutes=30),
        step_minutes=30,
        max_slots=3,
    )
    assert [start for start, _ in slots] == [_at(5, 9), _at(5, 9, 30), _at(5, 10)]


@pytest.mark.asyncio
async def test_query_freebusy_suggests_slots_free_in_every_calendar():
    service = _freebusy_service(
        {
            "primary": {
                "busy": [
                    {"start": "2026-12-01T08:00:00Z", "end": "2026-12-01T12:00:00Z"}
                ]
            },
            "bob@example.com": {
                "busy": [
                    {"start": "2026-12-01T12:00:00Z", "end": "2026-12-01T16:00:00Z"}
                ]
            },
            "carol@example.com": {
                "errors": [{"domain": "global", "reason": "notFound"}]
            },
        }
    )

    out = await _unwrap(query_freebusy)(
        service,
        EMAIL,
        time_min="2026-12-01",
        time_max="2026-12-02",
        calendar_ids=["primary", "bob@example.com", "carol@example.com"],
        suggest_duration_minutes=60,
    )

    # Busy 09:00-17:00 Paris time across both readable calendars.
    assert "Suggested free 60-minute slots (09:00-18:00 Europe/Paris, weekdays):" in out
    assert "  - Tue 2026-12-01 17:00-18:00 (start: 2026-12-01T17:00:00+01:00)" in out
    assert "Ignored, free/busy not readable: carol@example.com" in out
    body = service.freebusy().query.call_args.kwargs["body"]
    assert body["timeMin"] == "2026-11-30T23:00:00Z"


@pytest.mark.asyncio
async def test_query_freebusy_without_suggestions_is_unchanged():
    service = _freebusy_service({"primary": {"busy": []}})
    out = await _unwrap(query_freebusy)(
        service, EMAIL, time_min="2026-12-01", time_max="2026-12-02"
    )
    assert "Suggested" not in out
    service.settings().get().execute.assert_not_called()
    body = service.freebusy().query.call_args.kwargs["body"]
    assert body["timeMin"] == "2026-12-01T00:00:00Z"


@pytest.mark.asyncio
async def test_query_freebusy_rejects_inverted_working_hours():
    with pytest.raises(UserInputError, match="working_hours_end"):
        await _unwrap(query_freebusy)(
            _freebusy_service({"primary": {"busy": []}}),
            EMAIL,
            time_min="2026-12-01",
            time_max="2026-12-02",
            suggest_duration_minutes=30,
            working_hours_start="18:00",
            working_hours_end="09:00",
        )
