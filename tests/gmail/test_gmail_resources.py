"""Tests for the Gmail message/thread resources and the summarize_inbox prompt."""

from unittest.mock import AsyncMock

import pytest
from fastmcp import Client

import gmail.gmail_resources as gmail_resources
from core.server import server


@pytest.mark.asyncio
async def test_message_and_thread_resources_read_through_their_tools(monkeypatch):
    message = AsyncMock(return_value="Subject: Hi")
    thread = AsyncMock(return_value="Thread of 2")
    monkeypatch.setattr(gmail_resources, "get_gmail_message_content", message)
    monkeypatch.setattr(gmail_resources, "get_gmail_thread_content", thread)

    async with Client(server) as client:
        (message_content,) = await client.read_resource("gmail://messages/m1")
        (thread_content,) = await client.read_resource("gmail://threads/t1")

    message.assert_awaited_once_with(message_id="m1")
    thread.assert_awaited_once_with(thread_id="t1")
    assert (message_content.text, message_content.mime_type) == (
        "Subject: Hi",
        "text/plain",
    )
    assert thread_content.text == "Thread of 2"


@pytest.mark.asyncio
@pytest.mark.parametrize(("requested", "page_size"), [("5", 5), ("500", 50), ("0", 1)])
async def test_summarize_inbox_bounds_the_search(monkeypatch, requested, page_size):
    search = AsyncMock(return_value="Message ID: m1")
    monkeypatch.setattr(gmail_resources, "search_gmail_messages", search)

    async with Client(server) as client:
        result = await client.get_prompt(
            "summarize_inbox", {"query": "label:work", "max_messages": requested}
        )

    search.assert_awaited_once_with(
        query="label:work", page_size=page_size, include_headers=True
    )
    assert result.messages[0].content.text.endswith("Message ID: m1")
