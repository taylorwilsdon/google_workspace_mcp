"""Unit tests for the event_types and order_by filters of get_events."""

import inspect
import os
import sys
from typing import Any, Callable
from unittest.mock import Mock

import pytest
from pydantic import TypeAdapter

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gcalendar.calendar_tools import get_events

EMAIL = "user@example.com"


def _unwrap(tool: Any) -> Callable[..., Any]:
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _service() -> Mock:
    service = Mock()
    service.events().list().execute = Mock(return_value={"items": []})
    return service


def _list_kwargs(service: Mock) -> dict[str, Any]:
    return service.events().list.call_args.kwargs


@pytest.mark.asyncio
async def test_event_types_forwarded_without_duplicates() -> None:
    service = _service()
    await _unwrap(get_events)(
        service,
        EMAIL,
        time_min="2026-04-06T00:00:00Z",
        event_types=["birthday", "outOfOffice", "birthday"],
    )
    assert _list_kwargs(service)["eventTypes"] == ["birthday", "outOfOffice"]


@pytest.mark.asyncio
async def test_event_types_omitted_by_default() -> None:
    service = _service()
    await _unwrap(get_events)(service, EMAIL, time_min="2026-04-06T00:00:00Z")
    kwargs = _list_kwargs(service)
    assert "eventTypes" not in kwargs
    assert kwargs["orderBy"] == "startTime"


@pytest.mark.asyncio
async def test_unknown_event_type_rejected_before_request() -> None:
    service = _service()
    with pytest.raises(UserInputError, match="'meeting'"):
        await _unwrap(get_events)(service, EMAIL, event_types=["default", "meeting"])
    service.events().list.assert_called_once_with()


def test_event_types_accepts_json_encoded_array() -> None:
    annotation = (
        inspect.signature(_unwrap(get_events)).parameters["event_types"].annotation
    )
    adapter = TypeAdapter(annotation)
    assert adapter.validate_python('["birthday", "focusTime"]') == [
        "birthday",
        "focusTime",
    ]


@pytest.mark.asyncio
async def test_order_by_updated_overrides_default() -> None:
    service = _service()
    await _unwrap(get_events)(
        service, EMAIL, time_min="2026-04-06T00:00:00Z", order_by="updated"
    )
    assert _list_kwargs(service)["orderBy"] == "updated"


@pytest.mark.asyncio
async def test_order_by_updated_allowed_on_unexpanded_series() -> None:
    service = _service()
    await _unwrap(get_events)(service, EMAIL, single_events=False, order_by="updated")
    assert _list_kwargs(service)["orderBy"] == "updated"


@pytest.mark.asyncio
async def test_order_by_start_time_requires_single_events() -> None:
    with pytest.raises(UserInputError, match="single_events=True"):
        await _unwrap(get_events)(
            _service(), EMAIL, single_events=False, order_by="startTime"
        )
