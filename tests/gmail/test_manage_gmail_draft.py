"""Unit tests for manage_gmail_draft and draft updates through draft_gmail_message."""

import os
import sys
from unittest.mock import Mock

import pytest
from googleapiclient.errors import HttpError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.utils import UserInputError
from gmail.gmail_tools import draft_gmail_message, manage_gmail_draft

EMAIL = "user@example.com"


def _unwrap(tool):
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _headers(**values):
    return [{"name": name, "value": value} for name, value in values.items()]


def _not_found():
    return HttpError(Mock(status=404, reason="Not Found"), b'{"error": {}}')


@pytest.mark.asyncio
async def test_list_shows_draft_and_message_ids_with_headers():
    service = Mock()
    drafts = service.users().drafts()
    drafts.list().execute = Mock(
        return_value={
            "drafts": [{"id": "d1", "message": {"id": "m1", "threadId": "t1"}}],
            "nextPageToken": "next",
        }
    )
    drafts.get().execute = Mock(
        return_value={
            "id": "d1",
            "message": {
                "id": "m1",
                "threadId": "t1",
                "snippet": "Hello &amp; bye",
                "payload": {"headers": _headers(Subject="Quote", to="a@example.com")},
            },
        }
    )

    out = await _unwrap(manage_gmail_draft)(
        service, EMAIL, action="list", query="older_than:14d", page_size=99
    )

    assert "Draft ID: d1" in out
    assert "Message ID: m1" in out
    assert "Thread ID: t1" in out
    assert "Subject: Quote" in out
    assert "To: a@example.com" in out
    assert "Snippet: Hello & bye" in out
    assert out.endswith("Next page token: next")
    list_kwargs = drafts.list.call_args.kwargs
    assert list_kwargs["q"] == "older_than:14d"
    assert list_kwargs["maxResults"] == 25


@pytest.mark.asyncio
async def test_list_empty_page_keeps_the_page_token():
    service = Mock()
    service.users().drafts().list().execute = Mock(
        return_value={"nextPageToken": "more"}
    )
    out = await _unwrap(manage_gmail_draft)(service, EMAIL, action="list")
    assert "More pages remain." in out
    assert "Next page token: more" in out


@pytest.mark.asyncio
async def test_send_reports_each_draft_and_continues_after_failure():
    service = Mock()
    send = service.users().drafts().send
    send.return_value.execute.side_effect = [
        {"id": "m9", "threadId": "t9"},
        _not_found(),
    ]

    out = await _unwrap(manage_gmail_draft)(
        service, EMAIL, action="send", draft_ids=["d1", "d2"]
    )

    assert out.splitlines()[0] == "1/2 draft(s) sent."
    assert "Draft d1: sent, Message ID m9, Thread ID t9" in out
    assert "Draft d2: failed (HTTP 404)" in out
    assert send.call_args_list[-1].kwargs == {"userId": "me", "body": {"id": "d2"}}


@pytest.mark.asyncio
async def test_delete_uses_draft_ids():
    service = Mock()
    out = await _unwrap(manage_gmail_draft)(
        service, EMAIL, action="delete", draft_ids=["d1"]
    )
    assert out == "1/1 draft(s) deleted.\nDraft d1: deleted"
    service.users().drafts().delete.assert_called_with(userId="me", id="d1")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["send", "delete"])
async def test_send_and_delete_require_draft_ids(action):
    with pytest.raises(UserInputError, match="requires draft_ids"):
        await _unwrap(manage_gmail_draft)(Mock(), EMAIL, action=action)


@pytest.mark.asyncio
async def test_list_rejects_draft_ids():
    with pytest.raises(UserInputError):
        await _unwrap(manage_gmail_draft)(
            Mock(), EMAIL, action="list", draft_ids=["d1"]
        )


@pytest.mark.asyncio
async def test_draft_gmail_message_updates_the_given_draft():
    service = Mock()
    drafts = service.users().drafts()
    drafts.update().execute = Mock(return_value={"id": "d1"})

    out = await _unwrap(draft_gmail_message)(
        service,
        EMAIL,
        subject="New subject",
        body="New body",
        to="a@example.com",
        from_email=EMAIL,
        include_signature=False,
        draft_id="d1",
    )

    assert out == "Draft updated! Draft ID: d1"
    kwargs = drafts.update.call_args.kwargs
    assert kwargs["id"] == "d1"
    assert "raw" in kwargs["body"]["message"]
    drafts.create.assert_not_called()


@pytest.mark.asyncio
async def test_draft_gmail_message_rejects_draft_id_with_forward():
    with pytest.raises(UserInputError, match="draft_id"):
        await _unwrap(draft_gmail_message)(
            Mock(), EMAIL, forward_message_id="m1", draft_id="d1"
        )
