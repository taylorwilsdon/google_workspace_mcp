"""Unit tests for meeting slot suggestions in query_freebusy."""

import datetime
from typing import Any, Dict
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from core.utils import UserInputError
from gcalendar.calendar_helpers import (
    _ceil_to_slot_step,
    compute_free_slots,
    format_slot_suggestions,
)
from gcalendar.calendar_tools import query_freebusy

EMAIL = "user@example.com"
PARIS = ZoneInfo("Europe/Paris")
NEW_YORK = ZoneInfo("America/New_York")


def _unwrap(tool: Any) -> Any:
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _at(day: int, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime(2026, 12, day, hour, minute, tzinfo=PARIS)


def _freebusy_service(calendars: Dict[str, Any]) -> Mock:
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


def test_slots_skip_busy_periods_and_weekends() -> None:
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


def test_slots_do_not_overlap_and_respect_max() -> None:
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
async def test_query_freebusy_suggests_slots_free_in_every_calendar() -> None:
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
    assert body["timeMax"] == "2026-12-01T23:00:00Z"


@pytest.mark.asyncio
async def test_query_freebusy_without_suggestions_is_unchanged() -> None:
    service = _freebusy_service({"primary": {"busy": []}})
    out = await _unwrap(query_freebusy)(
        service, EMAIL, time_min="2026-12-01", time_max="2026-12-02"
    )
    assert "Suggested" not in out
    service.settings().get().execute.assert_not_called()
    body = service.freebusy().query.call_args.kwargs["body"]
    assert body["timeMin"] == "2026-12-01T00:00:00Z"


@pytest.mark.asyncio
async def test_query_freebusy_rejects_inverted_working_hours() -> None:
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


def _utc(value: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(value)


def test_slots_advance_through_repeated_dst_hour() -> None:
    busy_end = _utc("2026-11-01T06:30:00Z")
    assert _ceil_to_slot_step(busy_end, NEW_YORK, 30) == busy_end
    # 2026-11-01 01:00-02:00 repeats in New York; the busy end falls in the second pass.
    slots = compute_free_slots(
        [(_utc("2026-11-01T05:00:00Z"), _utc("2026-11-01T06:30:00Z"))],
        _utc("2026-11-01T04:00:00Z"),
        _utc("2026-11-02T04:00:00Z"),
        NEW_YORK,
        datetime.time(0),
        datetime.time(4),
        include_weekends=True,
        duration=datetime.timedelta(minutes=60),
        step_minutes=30,
        max_slots=10,
    )
    assert slots == [
        (_utc("2026-11-01T04:00:00Z"), _utc("2026-11-01T05:00:00Z")),
        (_utc("2026-11-01T06:30:00Z"), _utc("2026-11-01T07:30:00Z")),
        (_utc("2026-11-01T07:30:00Z"), _utc("2026-11-01T08:30:00Z")),
    ]


def test_slot_duration_is_elapsed_time_across_dst_gap() -> None:
    slots = compute_free_slots(
        [],
        _utc("2027-03-14T05:00:00Z"),
        _utc("2027-03-15T04:00:00Z"),
        NEW_YORK,
        datetime.time(1),
        datetime.time(4),
        include_weekends=True,
        duration=datetime.timedelta(minutes=120),
        step_minutes=30,
        max_slots=10,
    )
    assert slots == [(_utc("2027-03-14T06:00:00Z"), _utc("2027-03-14T08:00:00Z"))]


def test_working_hours_end_in_dst_gap_does_not_extend_the_window() -> None:
    slots = compute_free_slots(
        [],
        _utc("2027-03-14T05:00:00Z"),
        _utc("2027-03-15T04:00:00Z"),
        NEW_YORK,
        datetime.time(1),
        datetime.time(2, 30),
        include_weekends=True,
        duration=datetime.timedelta(minutes=30),
        step_minutes=30,
        max_slots=10,
    )
    assert slots == [(_utc("2027-03-14T06:00:00Z"), _utc("2027-03-14T06:30:00Z"))]


def test_unreadable_calendars_and_groups_are_ignored() -> None:
    lines = format_slot_suggestions(
        {
            "calendars": {
                "primary": {"busy": []},
                "carol@example.com": {
                    "errors": [{"reason": "notFound"}],
                    "busy": [
                        {"start": "2026-12-01T09:00:00Z", "end": "2026-12-01T10:00:00Z"}
                    ],
                },
            },
            "groups": {"team@example.com": {"errors": [{"reason": "groupTooBig"}]}},
        },
        "2026-12-01T00:00:00Z",
        "2026-12-02T00:00:00Z",
        "UTC",
        60,
        "09:00",
        "18:00",
    )
    assert lines[1].startswith("  - Tue 2026-12-01 09:00-10:00")
    assert lines[-1] == (
        "  Ignored, free/busy not readable: carol@example.com, team@example.com"
    )


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"working_hours_start": "09:00+01:00"}, "working_hours_start must be HH:MM"),
        ({"working_hours_end": "1800"}, "working_hours_end must be HH:MM"),
        ({"timezone": "Not/AZone"}, "Unknown time zone"),
        ({"suggest_duration_minutes": 0}, "must be positive"),
    ],
)
@pytest.mark.asyncio
async def test_query_freebusy_rejects_invalid_suggestion_inputs(
    overrides: Dict[str, Any], message: str
) -> None:
    with pytest.raises(UserInputError, match=message):
        await _unwrap(query_freebusy)(
            _freebusy_service({"primary": {"busy": []}}),
            EMAIL,
            time_min="2026-12-01",
            time_max="2026-12-02",
            **{"suggest_duration_minutes": 30, **overrides},
        )


@pytest.mark.asyncio
async def test_query_freebusy_explicit_timezone_skips_settings_lookup() -> None:
    service = _freebusy_service({"primary": {"busy": []}})
    out = await _unwrap(query_freebusy)(
        service,
        EMAIL,
        time_min="2026-12-01",
        time_max="2026-12-02",
        suggest_duration_minutes=60,
        timezone="America/New_York",
    )
    service.settings().get().execute.assert_not_called()
    body = service.freebusy().query.call_args.kwargs["body"]
    assert body["timeMin"] == "2026-12-01T05:00:00Z"
    assert body["timeMax"] == "2026-12-02T05:00:00Z"
    assert "(09:00-18:00 America/New_York, weekdays):" in out


@pytest.mark.asyncio
async def test_query_freebusy_rejects_unknown_timezone_without_suggestions() -> None:
    service = _freebusy_service({"primary": {"busy": []}})
    with pytest.raises(UserInputError, match="Unknown time zone 'Europe/Pariss'"):
        await _unwrap(query_freebusy)(
            service,
            EMAIL,
            time_min="2026-12-01",
            time_max="2026-12-02",
            timezone="Europe/Pariss",
        )
    service.freebusy().query().execute.assert_not_called()


def test_no_suggestions_when_no_calendar_is_readable() -> None:
    lines = format_slot_suggestions(
        {
            "calendars": {
                "carol@example.com": {"errors": [{"reason": "notFound"}]},
                "dave@example.com": {"errors": [{"reason": "notFound"}]},
            }
        },
        "2026-12-01T00:00:00Z",
        "2026-12-02T00:00:00Z",
        "UTC",
        60,
        "09:00",
        "18:00",
    )
    assert lines[1:] == [
        "  Availability could not be determined: no requested calendar is readable.",
        "  Ignored, free/busy not readable: carol@example.com, dave@example.com",
    ]
