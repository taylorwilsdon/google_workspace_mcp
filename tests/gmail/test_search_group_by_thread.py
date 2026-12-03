"""Unit tests for search_gmail_messages(group_by_thread=True)."""

import os
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from gmail.gmail_tools import search_gmail_messages

EMAIL = "user@example.com"


def _unwrap(tool):
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _headers(**values):
    return [{"name": name, "value": value} for name, value in values.items()]


def _service(threads, next_page_token=None):
    service = Mock()
    response = {"threads": threads}
    if next_page_token:
        response["nextPageToken"] = next_page_token
    service.users().threads().list().execute = Mock(return_value=response)
    return service


@pytest.mark.asyncio
async def test_lists_threads_instead_of_messages():
    service = _service([{"id": "t1", "snippet": "a &amp; b"}], next_page_token="p2")

    out = await _unwrap(search_gmail_messages)(
        service, "in:inbox", EMAIL, page_size=5, page_token="p1", group_by_thread=True
    )

    assert "1. Thread ID: t1" in out
    assert "Snippet: a & b" in out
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
async def test_include_headers_summarises_each_thread():
    service = _service([{"id": "t1"}])
    service.users().threads().get().execute = Mock(
        return_value={
            "id": "t1",
            "messages": [
                {
                    "id": "m1",
                    "labelIds": ["INBOX"],
                    "payload": {"headers": _headers(Subject="Topic", From="a@x")},
                },
                {
                    "id": "m2",
                    "labelIds": ["INBOX", "UNREAD"],
                    "payload": {"headers": _headers(From="b@x", date="Mon")},
                },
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
async def test_failed_thread_read_degrades_that_row():
    service = _service([{"id": "t1"}])
    service.users().threads().get().execute = Mock(side_effect=ValueError("boom"))

    out = await _unwrap(search_gmail_messages)(
        service, "x", EMAIL, include_headers=True, group_by_thread=True
    )

    assert "1. Thread ID: t1" in out
    assert "Headers: unavailable (metadata fetch failed)" in out


@pytest.mark.asyncio
async def test_no_threads_found():
    out = await _unwrap(search_gmail_messages)(
        _service([]), "nothing", EMAIL, group_by_thread=True
    )
    assert out == "No threads found for query: 'nothing'"
