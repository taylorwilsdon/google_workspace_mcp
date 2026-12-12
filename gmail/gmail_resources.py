"""
Gmail MCP resources and prompts.

None of these are tools, so they add nothing to the tool list. Each reads
through the tool it is backed by, so output, limits and errors match the tool.
"""

import logging

from core.server import server
from core.tool_registry import backed_by_tool
from gmail.gmail_helpers import summarize_inbox_prompt
from gmail.gmail_tools import (
    get_gmail_message_content,
    get_gmail_thread_content,
    search_gmail_messages,
)

logger = logging.getLogger(__name__)

# Upper bound for summarize_inbox, which fetches headers for every message.
SUMMARIZE_INBOX_MAX_MESSAGES = 50


@server.resource(
    "gmail://messages/{message_id}",
    name="gmail_message",
    title="Gmail Message",
    description="Headers and text body of a Gmail message.",
)
@backed_by_tool("get_gmail_message_content")
async def gmail_message_resource(message_id: str) -> str:
    return await get_gmail_message_content(message_id=message_id)


@server.resource(
    "gmail://threads/{thread_id}",
    name="gmail_thread",
    title="Gmail Thread",
    description="Every message of a Gmail conversation, with headers and text bodies.",
)
@backed_by_tool("get_gmail_thread_content")
async def gmail_thread_resource(thread_id: str) -> str:
    return await get_gmail_thread_content(thread_id=thread_id)


@server.prompt(
    name="summarize_inbox",
    title="Summarize Inbox",
    description="Summarize Gmail messages matching a search (default: unread inbox).",
)
@backed_by_tool("search_gmail_messages")
async def summarize_inbox(
    query: str = "in:inbox is:unread", max_messages: int = 20
) -> str:
    page_size = min(max(max_messages, 1), SUMMARIZE_INBOX_MAX_MESSAGES)
    results = await search_gmail_messages(
        query=query, page_size=page_size, include_headers=True
    )
    return summarize_inbox_prompt(results)
