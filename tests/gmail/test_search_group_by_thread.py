"""Unit tests for search_gmail_messages(group_by_thread=True)."""

import os
import sys
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import AsyncMock, Mock, patch

import pytest
from googleapiclient.errors import HttpError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from gmail.gmail_tools import search_gmail_messages

EMAIL = "user@example.com"


def _unwrap(tool: Any) -> Callable[..., Any]:
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _headers(**values: str) -> List[Dict[str, str]]:
    return [{"name": name, "value": value} for name, value in values.items()]


def _service(
    threads: List[Dict[str, Any]], next_page_token: Optional[str] = None
) -> Mock:
    service = Mock()
    response: Dict[str, Any] = {"threads": threads}
    if next_page_token:
        response["nextPageToken"] = next_page_token
    service.users().threads().list().execute = Mock(return_value=response)
    return service


def _message(message_id: str, labels: List[str], **headers: str) -> Dict[str, Any]:
    return {
        "id": message_id,
        "labelIds": labels,
        "payload": {"headers": _headers(**headers)},
    }


@pytest.mark.asyncio
async def test_lists_threads_instead_of_messages() -> None:
    service = _service([{"id": "t1", "snippet": "a &amp;\n  b"}], next_page_token="p2")

    out = await _unwrap(search_gmail_messages)(
        service, "in:inbox", EMAIL, page_size=5, page_token="p1", group_by_thread=True
    )

    assert "1. Thread ID: t1" in out
    assert "Snippet: a & b\n" in out
    assert "Thread Link: https://mail.google.com/" in out
    assert out.endswith("Next page token: p2")
    kwargs = service.users().threads().list.call_args.kwargs
    assert kwargs == {
        "userId": "me",
        "q": "in:inbox",
        "maxResults": 5,
        "pageToken": "p1",
    }
    service.users().messages().list.assert_not_called()
    service.users().threads().get.assert_not_called()


@pytest.mark.asyncio
async def test_include_headers_summarises_each_thread() -> None:
    service = _service([{"id": "t1"}])
    service.users().threads().get().execute = Mock(
        return_value={
            "id": "t1",
            "messages": [
                _message("m1", ["INBOX"], Subject="Topic", From="a@x"),
                _message("m2", ["INBOX", "UNREAD"], From="b@x", date="Mon"),
            ],
        }
    )

    out = await _unwrap(search_gmail_messages)(
        service, "is:unread", EMAIL, include_headers=True, group_by_thread=True
    )

    assert "Messages: 2" in out
    assert "Subject: Topic" in out
    assert "Last From: b@x" in out
    assert "Last Date: Mon" in out
    assert "Last Message ID: m2" in out
    assert "Labels: INBOX, UNREAD" in out
    get_kwargs = service.users().threads().get.call_args.kwargs
    assert get_kwargs["format"] == "metadata"


@pytest.mark.asyncio
async def test_drafts_trash_and_spam_do_not_count_as_last_message() -> None:
    service = _service([{"id": "t1"}])
    service.users().threads().get().execute = Mock(
        return_value={
            "messages": [
                _message("m1", ["INBOX"], Subject="Quote", From="vendor@x", Date="Mon"),
                _message("m2", ["TRASH"], From="trashed@x", Date="Tue"),
                _message("m3", ["SPAM"], From="spam@x", Date="Wed"),
                _message("m4", ["DRAFT"], Subject="Re: Quote", From=EMAIL, Date="Thu"),
            ]
        }
    )

    out = await _unwrap(search_gmail_messages)(
        service, "x", EMAIL, include_headers=True, group_by_thread=True
    )

    assert "Messages: 1" in out
    assert "Last From: vendor@x" in out
    assert "Last Date: Mon" in out
    assert "Last Message ID: m1" in out
    assert "Labels: DRAFT, INBOX, SPAM, TRASH" in out


@pytest.mark.asyncio
async def test_draft_only_thread_still_summarised() -> None:
    service = _service([{"id": "t1"}])
    service.users().threads().get().execute = Mock(
        return_value={
            "messages": [_message("m1", ["DRAFT"], Subject="Idea", From=EMAIL)]
        }
    )

    out = await _unwrap(search_gmail_messages)(
        service, "in:drafts", EMAIL, include_headers=True, group_by_thread=True
    )

    assert "Messages: 1" in out
    assert "Subject: Idea" in out
    assert "Last Message ID: m1" in out


@pytest.mark.asyncio
async def test_failed_thread_read_degrades_that_row() -> None:
    service = _service([{"id": "t1"}, {"id": "t2"}])
    service.users().threads().get().execute = Mock(
        side_effect=[ValueError("boom"), {"messages": [_message("m2", [], From="b@x")]}]
    )

    out = await _unwrap(search_gmail_messages)(
        service, "x", EMAIL, include_headers=True, group_by_thread=True
    )

    assert "1. Thread ID: t1\n     Headers: unavailable (metadata fetch failed)" in out
    assert "Last From: b@x" in out


@pytest.mark.asyncio
async def test_throttled_read_skips_remaining_thread_reads() -> None:
    service = _service([{"id": "t1"}, {"id": "t2"}, {"id": "t3"}])
    service.users().threads().get().execute = Mock(
        side_effect=HttpError(Mock(status=429), b"rate limited")
    )

    with patch("gmail.gmail_helpers.asyncio.sleep", new=AsyncMock()):
        out = await _unwrap(search_gmail_messages)(
            service, "x", EMAIL, include_headers=True, group_by_thread=True
        )

    assert service.users().threads().get().execute.call_count == 4
    assert out.count("Headers: unavailable (metadata fetch failed)") == 3


@pytest.mark.asyncio
async def test_no_threads_found() -> None:
    out = await _unwrap(search_gmail_messages)(
        _service([]), "nothing", EMAIL, group_by_thread=True
    )
    assert out == "No threads found for query: 'nothing'"


@pytest.mark.asyncio
async def test_empty_page_keeps_next_page_token() -> None:
    out = await _unwrap(search_gmail_messages)(
        _service([], next_page_token="p2"), "nothing", EMAIL, group_by_thread=True
    )
    assert out == "No threads found for query: 'nothing'\nNext page token: p2"


@pytest.mark.asyncio
async def test_server_error_on_one_thread_does_not_stop_later_reads() -> None:
    service = _service([{"id": "t1"}, {"id": "t2"}])
    service.users().threads().get().execute = Mock(
        side_effect=[HttpError(Mock(status=500), b"backend error")] * 4
        + [{"messages": [_message("m2", [], From="b@x")]}]
    )

    with patch("gmail.gmail_helpers.asyncio.sleep", new=AsyncMock()):
        out = await _unwrap(search_gmail_messages)(
            service, "x", EMAIL, include_headers=True, group_by_thread=True
        )

    assert out.count("Headers: unavailable (metadata fetch failed)") == 1
    assert "Last From: b@x" in out
