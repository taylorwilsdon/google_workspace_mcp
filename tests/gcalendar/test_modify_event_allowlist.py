"""Allowlist enforcement on Calendar event writes, RSVPs and calendar sharing."""

import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from googleapiclient.errors import HttpError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.recipient_allowlist import (
    ALLOWLIST_ENV,
    PUBLIC_SHARING_ENV,
    RecipientNotAllowedError,
)
from gcalendar.calendar_helpers import _manage_calendar_acl
from gcalendar.calendar_tools import (
    _create_event_impl,
    _modify_event_impl,
    _rsvp_event_impl,
)

SELF = {"email": "user@example.com", "self": True}


def _service(existing_event):
    """Build a mock Calendar service whose events().get returns existing_event."""
    service = Mock()
    service.events().get().execute = Mock(return_value=existing_event)
    service.events().patch().execute = Mock(
        return_value={"id": "evt1", "htmlLink": "https://example.test/evt1"}
    )
    return service


async def _modify(service, **fields):
    """Call _modify_event_impl for event 'evt1' with the given field updates."""
    return await _modify_event_impl(
        service=service,
        user_google_email="user@example.com",
        event_id="evt1",
        **fields,
    )


@pytest.mark.asyncio
async def test_update_refuses_when_preserved_attendee_is_unlisted(monkeypatch):
    """Preserved unlisted attendees are refused before the patch is sent."""
    monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
    service = _service({"attendees": [SELF, {"email": "stranger@example.com"}]})
    with pytest.raises(RecipientNotAllowedError, match="stranger@example.com"):
        await _modify(service, summary="New title")
    service.events().patch().execute.assert_not_called()


@pytest.mark.asyncio
async def test_update_allows_listed_attendees_self_and_resources(monkeypatch):
    """Listed attendees, the account's own entry and room resources pass."""
    monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
    service = _service(
        {
            "attendees": [
                SELF,
                {"email": "mum@example.com"},
                {"email": "room@resource.calendar.google.com", "resource": True},
            ]
        }
    )
    await _modify(service, summary="New title")
    service.events().patch().execute.assert_called_once()


@pytest.mark.asyncio
async def test_update_unchanged_when_allowlist_inactive(monkeypatch):
    """With the allowlist off, preserved attendees are not checked."""
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
    service = _service({"attendees": [SELF, {"email": "stranger@example.com"}]})
    await _modify(service, summary="New title")
    service.events().patch().execute.assert_called_once()


@pytest.mark.asyncio
async def test_rsvp_comment_to_unlisted_organizer_refused(monkeypatch):
    """A bare RSVP passes; one with a comment to an unlisted organizer is refused."""
    monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
    event = {"attendees": [SELF], "organizer": {"email": "stranger@example.com"}}
    await _rsvp_event_impl(_service(event), "user@example.com", "evt1", "accepted")
    with pytest.raises(RecipientNotAllowedError, match="stranger@example.com"):
        await _rsvp_event_impl(
            _service(event), "user@example.com", "evt1", "accepted", comment="See you"
        )


@pytest.mark.asyncio
async def test_caller_supplied_self_flag_does_not_bypass(monkeypatch):
    """A caller-supplied attendee dict flagged self is still judged by address."""
    monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
    service = _service({"attendees": [SELF]})
    with pytest.raises(RecipientNotAllowedError, match="stranger@example.com"):
        await _modify(
            service,
            attendees=[SELF, {"email": "stranger@example.com", "self": True}],
        )
    service.events().patch().execute.assert_not_called()


_SERIES = {
    "id": "series1",
    "attendees": [SELF, {"email": "stranger@example.com"}],
    "start": {"dateTime": "2026-01-05T12:00:00Z"},
    "end": {"dateTime": "2026-01-05T13:00:00Z"},
    "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO"],
}
_INSTANCE = {
    "id": "series1_20260511T120000Z",
    "recurringEventId": "series1",
    "originalStartTime": {"dateTime": "2026-05-11T12:00:00Z"},
}


@pytest.mark.parametrize(
    ("allowlist", "refused"), [("mum@example.com", True), ("*@example.com", False)]
)
@pytest.mark.asyncio
async def test_split_checks_attendees_carried_into_new_series(
    monkeypatch, allowlist, refused
):
    """this_and_following invites the series' attendees, so they are checked first."""
    monkeypatch.setenv(ALLOWLIST_ENV, allowlist)
    service = Mock()
    events = service.events.return_value
    events.get.return_value.execute.side_effect = [_INSTANCE, _SERIES]
    events.insert.return_value.execute.return_value = {"id": "series2"}
    if refused:
        with pytest.raises(RecipientNotAllowedError, match="stranger@example.com"):
            await _modify(service, summary="New", this_and_following=True)
        events.patch.assert_not_called()
        events.insert.assert_not_called()
    else:
        await _modify(service, summary="New", this_and_following=True)
        events.insert.assert_called_once()


@pytest.mark.asyncio
async def test_split_can_drop_an_unlisted_guest(monkeypatch):
    """The original series only gets a recurrence change, so its guest is not a refusal."""
    monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
    service = Mock()
    events = service.events.return_value
    events.get.return_value.execute.side_effect = [_INSTANCE, _SERIES]
    events.insert.return_value.execute.return_value = {"id": "series2"}
    await _modify(
        service, summary="New", attendees=["mum@example.com"], this_and_following=True
    )
    assert list(events.patch.call_args.kwargs["body"]) == ["recurrence"]
    invited = events.insert.call_args.kwargs["body"]["attendees"]
    assert [guest["email"] for guest in invited] == ["mum@example.com"]


async def _share(service, scope_type, scope_value=None):
    """Call the calendar sharing helper's share action."""
    return await _manage_calendar_acl(
        service,
        user_google_email="user@example.com",
        action="share",
        calendar_id="primary",
        role="reader",
        scope_type=scope_type,
        scope_value=scope_value,
        rule_id=None,
        send_notifications=True,
        page_token=None,
    )


@pytest.mark.parametrize(
    ("scope_type", "scope_value", "allowed"),
    [
        ("User", "mum@example.com", True),
        ("group", "stranger@example.com", False),
        ("domain", "example.com", False),
        ("default", None, False),
    ],
)
@pytest.mark.asyncio
async def test_calendar_share_is_gated(monkeypatch, scope_type, scope_value, allowed):
    """User and group shares are checked by address; domain and public shares are blocked."""
    monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
    monkeypatch.delenv(PUBLIC_SHARING_ENV, raising=False)
    service = Mock()
    acl = service.acl.return_value
    acl.insert.return_value.execute.return_value = {"id": "rule", "scope": {}}
    if allowed:
        await _share(service, scope_type, scope_value)
        acl.insert.assert_called_once()
    else:
        with pytest.raises(RecipientNotAllowedError):
            await _share(service, scope_type, scope_value)
        acl.insert.assert_not_called()


@pytest.mark.asyncio
async def test_create_refuses_unlisted_attendee(monkeypatch):
    """create_event refuses an unlisted attendee before inserting."""
    monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
    service = Mock()
    with pytest.raises(RecipientNotAllowedError, match="stranger@example.com"):
        await _create_event_impl(
            service=service,
            user_google_email="user@example.com",
            summary="Sync",
            start_time="2026-04-06T09:00:00Z",
            end_time="2026-04-06T09:30:00Z",
            attendees=["mum@example.com", "stranger@example.com"],
        )
    service.events().insert.assert_not_called()


@pytest.mark.parametrize(
    ("allowlist", "patched"), [(None, True), ("*", True), ("mum@example.com", False)]
)
@pytest.mark.asyncio
async def test_unreadable_existing_event_fails_closed(monkeypatch, allowlist, patched):
    """When the existing event cannot be read, the update proceeds only when nothing is checked."""
    if allowlist is None:
        monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
    else:
        monkeypatch.setenv(ALLOWLIST_ENV, allowlist)
    service = _service({})
    service.events().get().execute.side_effect = HttpError(
        SimpleNamespace(status=500, reason="Backend Error"), b""
    )
    if patched:
        await _modify(service, summary="New title")
    else:
        with pytest.raises(HttpError):
            await _modify(service, summary="New title")
    assert service.events().patch().execute.called is patched


@pytest.mark.parametrize(
    ("rule_id", "allowed"),
    [
        ("user:mum@example.com", True),
        ("user:stranger@example.com", False),
        ("domain:example.com", False),
        ("default", False),
    ],
)
@pytest.mark.asyncio
async def test_calendar_sharing_update_is_gated(monkeypatch, rule_id, allowed):
    """Raising an existing rule is checked like a new share."""
    monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
    monkeypatch.delenv(PUBLIC_SHARING_ENV, raising=False)
    service = Mock()
    acl = service.acl.return_value
    acl.patch.return_value.execute.return_value = {"id": rule_id, "scope": {}}
    call = _manage_calendar_acl(
        service,
        user_google_email="user@example.com",
        action="update_sharing",
        calendar_id="primary",
        role="writer",
        scope_type="user",
        scope_value=None,
        rule_id=rule_id,
        send_notifications=True,
        page_token=None,
    )
    if allowed:
        await call
        acl.patch.assert_called_once()
    else:
        with pytest.raises(RecipientNotAllowedError):
            await call
        acl.patch.assert_not_called()
