"""
Google Chat MCP Tools

This module provides MCP tools for interacting with Google Chat API.
"""

import base64
import logging
import asyncio
import ssl
from typing import List, Optional

import httpx
from fastmcp.exceptions import ToolError
from googleapiclient.errors import HttpError

from mcp.types import ToolAnnotations

# Auth & server utilities
from auth.service_decorator import require_google_service, require_multiple_services
from core.file_limits import FileTooLargeError, download_http_url_bytes
from core.gcs_attachment_storage import gcs_files_enabled
from core.recipient_allowlist import enforce_recipients
from core.server import server
from core.utils import (
    StringList,
    TransientNetworkError,
    UserInputError,
    handle_http_errors,
    hide_local_file_args,
    is_rate_limit_or_quota_error,
)
from gchat.chat_helpers import (
    _checked_chat_attachments,
    _clean_emails,
    _create_message,
    _execute_chat_request,
    _extract_rich_links,
    _format_search_message_ids,
    _format_space_members,
    _get_chat_message_json,
    _name_spaces,
    _none_if_blank,
    _none_if_null_sentinel,
    _normalize_message_resource_name,
    _normalize_space_resource_name,
    _pin_message,
    _resolve_sender,
    _setup_space,
    _upload_chat_attachments,
    _validate_space_target,
)

logger = logging.getLogger(__name__)


_SEARCH_MESSAGES_MAX_CONCURRENT_SPACE_FETCHES = 1
_SEARCH_MESSAGES_SSL_RETRIES = 3


@server.tool(
    title="List Spaces",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@require_multiple_services(
    [
        {
            "service_type": "chat",
            "scopes": "chat_spaces_readonly",
            "param_name": "chat_service",
        },
        {
            "service_type": "people",
            "scopes": "contacts_read",
            "param_name": "people_service",
        },
    ]
)
@handle_http_errors("list_spaces", service_type="chat")
async def list_spaces(
    chat_service,
    people_service,
    user_google_email: str,
    page_size: int = 100,
    space_type: str = "all",  # "all", "room", "dm"
    space_id: Optional[str] = None,
    page_token: Optional[str] = None,
) -> str:
    """
    Lists Google Chat spaces (rooms and direct messages) accessible to the user,
    or the members of one space.

    Args:
        space_id: Space (spaces/X or a bare ID X) whose members to list instead
            of spaces, up to page_size: people, apps and groups with role and
            invite state.
        page_token: Token for the next page of spaces, taken from a previous
            response. Keep all other arguments unchanged. Not used with space_id.

    Returns:
        str: A formatted list of Google Chat spaces, or of the members of space_id.
            When more spaces remain, a "Next page token" line is appended.
    """
    space_id = _none_if_blank(space_id)
    page_token = _none_if_blank(page_token)
    if space_id is not None:
        space_id = _normalize_space_resource_name(space_id)
        logger.info(f"[list_spaces] Members of {space_id}")
        return await _format_space_members(
            chat_service, people_service, space_id, max(page_size, 1)
        )

    logger.info(f"[list_spaces] Email={user_google_email}, Type={space_type}")

    # Build filter based on space_type
    filter_param = None
    if space_type == "room":
        filter_param = 'spaceType = "SPACE"'
    elif space_type == "dm":
        filter_param = 'spaceType = "DIRECT_MESSAGE"'

    request_params = {"pageSize": page_size}
    if filter_param:
        request_params["filter"] = filter_param
    if page_token:
        request_params["pageToken"] = page_token

    response = await asyncio.to_thread(
        chat_service.spaces().list(**request_params).execute
    )

    spaces = response.get("spaces", [])
    next_page_token = response.get("nextPageToken")
    if not spaces:
        if next_page_token:
            return (
                f"No Chat spaces on this page for type '{space_type}', "
                f"and more pages remain.\nNext page token: {next_page_token}"
            )
        if page_token:
            return f"No more Chat spaces for type '{space_type}'."
        return f"No Chat spaces found for type '{space_type}'."

    space_labels = await _name_spaces(
        chat_service, people_service, spaces, user_google_email
    )
    output = [f"Found {len(spaces)} Chat spaces (type: {space_type}):"]
    for space in spaces:
        space_id = space.get("name", "")
        space_name = space_labels[space.get("name")]
        space_type_actual = space.get("spaceType", "UNKNOWN")
        output.append(f"- {space_name} (ID: {space_id}, Type: {space_type_actual})")

    if next_page_token:
        output.append(f"Next page token: {next_page_token}")
    return "\n".join(output)


@server.tool(
    title="Get Messages",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@require_multiple_services(
    [
        {
            "service_type": "chat",
            "scopes": ["chat_read", "chat_spaces_readonly"],
            "param_name": "chat_service",
        },
        {
            "service_type": "people",
            "scopes": "contacts_read",
            "param_name": "people_service",
        },
    ]
)
@handle_http_errors("get_messages", service_type="chat")
async def get_messages(
    chat_service,
    people_service,
    user_google_email: str,
    space_id: str,
    page_size: int = 50,
    order_by: str = "createTime desc",
    message_filter: Optional[str] = None,
    page_token: Optional[str] = None,
    message_id: Optional[str] = None,
) -> str:
    """
    Lists Chat messages, or retrieves one message as JSON including cards and buttons.

    Args:
        message_filter: Optional filter string using the Chat API filter syntax.
                        Supports createTime and thread.name.
                        Examples:
                          'createTime > "2026-03-18T00:00:00-03:00"'
                          'createTime > "2026-03-18T00:00:00-03:00" AND createTime < "2026-03-19T00:00:00-03:00"'
                          'thread.name = spaces/X/threads/Y'
        page_token: Token for the next page, taken from a previous response. Keep all other arguments unchanged.
        message_id: Full resource name (spaces/X/messages/Y) in space_id. If set,
                    returns that one message as JSON and ignores the listing options.

    Returns:
        str: A single message as JSON when message_id is provided; otherwise,
            formatted messages with a next page token when more messages remain.
    """
    space_id = _normalize_space_resource_name(space_id)
    message_id = _none_if_blank(message_id)
    if message_id is not None:
        return await _get_chat_message_json(chat_service, space_id, message_id)
    logger.info(f"[get_messages] Space ID: '{space_id}' for user '{user_google_email}'")

    # Get space info first
    space_info = await asyncio.to_thread(
        chat_service.spaces().get(name=space_id).execute
    )
    space_labels = await _name_spaces(
        chat_service, people_service, [space_info], user_google_email
    )
    space_name = space_labels[space_info.get("name")]

    # Get messages
    list_params = {"parent": space_id, "pageSize": page_size, "orderBy": order_by}
    if message_filter is not None:
        list_params["filter"] = message_filter
    if page_token:
        list_params["pageToken"] = page_token
    response = await asyncio.to_thread(
        chat_service.spaces().messages().list(**list_params).execute
    )

    messages = response.get("messages", [])
    next_page_token = response.get("nextPageToken")
    if not messages:
        if next_page_token:
            return (
                f"No messages on this page in space '{space_name}' (ID: {space_id}), "
                f"and more pages remain.\nNext page token: {next_page_token}"
            )
        matching = " matching the filter" if message_filter else ""
        if page_token:
            return (
                f"No more messages{matching} in space '{space_name}' (ID: {space_id})."
            )
        return f"No messages{matching} found in space '{space_name}' (ID: {space_id})."

    # Pre-resolve unique senders sequentially. The underlying googleapiclient/httplib2
    # service objects are not safe to fan out across worker threads.
    sender_lookup = {}
    for msg in messages:
        s = msg.get("sender", {})
        key = s.get("name", "")
        if key and key not in sender_lookup:
            sender_lookup[key] = s
    sender_map = {}
    for key, sender_obj in sender_lookup.items():
        sender_map[key] = await _resolve_sender(
            people_service, sender_obj, user_google_email
        )

    output = [f"Messages from '{space_name}' (ID: {space_id}):\n"]
    for msg in messages:
        sender_obj = msg.get("sender", {})
        sender_key = sender_obj.get("name", "")
        sender = sender_map.get(sender_key) or await _resolve_sender(
            people_service, sender_obj, user_google_email
        )
        create_time = msg.get("createTime", "Unknown Time")
        text_content = msg.get("text", "No text content")
        msg_name = msg.get("name", "")

        output.append(f"[{create_time}] {sender}:")
        output.append(f"  {text_content}")
        rich_links = _extract_rich_links(msg)
        for url in rich_links:
            output.append(f"  [linked: {url}]")
        # Show attachments
        attachments = msg.get("attachment", [])
        for idx, att in enumerate(attachments):
            att_name = att.get("contentName", "unnamed")
            att_type = att.get("contentType", "unknown type")
            att_resource = att.get("name", "")
            output.append(f"  [attachment {idx}: {att_name} ({att_type})]")
            if att_resource:
                output.append(
                    f"  Use download_chat_attachment(message_id='{msg_name}', attachment_index={idx}) to download"
                )
        # Show thread info if this is a threaded reply
        thread = msg.get("thread", {})
        if msg.get("threadReply") and thread.get("name"):
            output.append(f"  [thread: {thread['name']}]")
        # Show emoji reactions
        reactions = msg.get("emojiReactionSummaries", [])
        if reactions:
            parts = []
            for r in reactions:
                emoji = r.get("emoji", {})
                symbol = emoji.get("unicode", "")
                if not symbol:
                    ce = emoji.get("customEmoji", {})
                    symbol = f":{ce.get('uid', '?')}:"
                count = r.get("reactionCount", 0)
                parts.append(f"{symbol}x{count}")
            output.append(f"  [reactions: {', '.join(parts)}]")
        output.append(f"  (Message ID: {msg_name})\n")

    if next_page_token:
        output.append(f"Next page token: {next_page_token}")
    return "\n".join(output)


@server.tool(
    title="Send Message",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@hide_local_file_args("attachment_paths")
@require_google_service("chat", "chat_write")
@handle_http_errors("send_message", service_type="chat")
async def send_message(
    service,
    user_google_email: str,
    message_text: str,
    space_id: Optional[str] = None,
    thread_key: Optional[str] = None,
    thread_name: Optional[str] = None,
    message_name: Optional[str] = None,
    create_space_name: Optional[str] = None,
    member_emails: Optional[List[str]] = None,
    pin: bool = False,
    attachment_paths: Optional[StringList] = None,
) -> str:
    """
    Sends a message to a Google Chat space, or edits a message already sent there.
    Can also create a new named space first, attach local files, and pin the
    sent or edited message.

    Args:
        space_id: Target space (e.g. spaces/X). Required unless create_space_name is set.
        thread_name: Reply in an existing thread by its resource name (e.g. spaces/X/threads/Y).
        thread_key: Reply in a thread by app-defined key (creates thread if not found).
        message_name: Edit this message in place instead of sending a new one
            (e.g. spaces/X/messages/Y, as returned by send_message or get_messages).
            Must be a message of space_id. Only the text is replaced, and only the
            author can edit their own message.
        create_space_name: Create a new named space with this display name, then
            send the message into it. Cannot be combined with space_id,
            message_name or thread_name.
        member_emails: With create_space_name, email addresses of people (not
            groups) to add to the new space, at most 49. You are added automatically.
        pin: Pin the sent or edited message in its space.
        attachment_paths: Local files to attach to a new message, read from the
            server's filesystem within ALLOWED_FILE_DIRS. Not used with message_name.

    Returns:
        str: Confirmation message with the sent or updated message details.
    """
    space_id = _none_if_blank(space_id)
    if space_id is not None:
        space_id = _normalize_space_resource_name(space_id)
    thread_key = _none_if_blank(thread_key)
    thread_name = _none_if_blank(thread_name)
    message_name = _none_if_null_sentinel(message_name)
    attachment_paths = attachment_paths or None
    create_space_name = _none_if_blank(create_space_name)
    member_emails = _clean_emails(member_emails, user_google_email)
    logger.info(f"[send_message] Email: '{user_google_email}', Space: '{space_id}'")

    _validate_space_target(
        space_id, message_name, create_space_name, member_emails, thread_name
    )

    if message_name is not None:
        if attachment_paths:
            raise UserInputError(
                "attachment_paths cannot be combined with message_name: "
                "editing a message replaces only its text."
            )
        if thread_name or thread_key:
            raise UserInputError(
                "message_name cannot be combined with thread_name or thread_key: "
                "editing a message cannot move it to another thread."
            )
        message_name = _normalize_message_resource_name(message_name, "message_name")
        if message_name.split("/messages/", 1)[0] != space_id:
            raise UserInputError(
                f"message_name '{message_name}' does not belong to space '{space_id}'. "
                "Expected the full resource name, e.g. spaces/X/messages/Y."
            )

        message = await asyncio.to_thread(
            service.spaces()
            .messages()
            .patch(
                name=message_name,
                updateMask="text",
                body={"text": message_text},
            )
            .execute
        )

        update_time = message.get("lastUpdateTime") or message.get("createTime", "")
        msg = (
            f"Message updated in space '{space_id}' by {user_google_email}. "
            f"Message ID: {message.get('name', message_name)}, Time: {update_time}"
        )
        if pin:
            msg += f"\n{await _pin_message(service, space_id, message_name)}"
        logger.info(
            f"Successfully updated message '{message_name}' by {user_google_email}"
        )
        return msg

    space_note = ""
    message_body = {"text": message_text}
    async with _checked_chat_attachments(attachment_paths) as files:
        if create_space_name is not None:
            enforce_recipients(member_emails, "send_message")
            space_id, space_note = await _setup_space(
                service, create_space_name, member_emails
            )
        if files:
            message_body["attachment"] = await _upload_chat_attachments(
                service, space_id, files, created_space=create_space_name is not None
            )

    request_params = {"parent": space_id, "body": message_body}

    # Thread reply support
    if thread_name:
        message_body["thread"] = {"name": thread_name}
        request_params["messageReplyOption"] = "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
    elif thread_key:
        message_body["thread"] = {"threadKey": thread_key}
        request_params["messageReplyOption"] = "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"

    message = await _create_message(
        service, request_params, created_space=create_space_name is not None
    )

    sent_message_name = message.get("name", "")
    create_time = message.get("createTime", "")

    msg = f"{space_note}Message sent to space '{space_id}' by {user_google_email}. Message ID: {sent_message_name}, Time: {create_time}"
    if attachment_paths:
        names = ", ".join(
            a.get("contentName", "") for a in message.get("attachment", [])
        )
        msg += f", Attachments: {len(message_body['attachment'])} ({names})"
    if pin:
        msg += f"\n{await _pin_message(service, space_id, sent_message_name)}"
    logger.info(
        f"Successfully sent message to space '{space_id}' by {user_google_email}"
    )
    return msg


@server.tool(
    title="Search Messages",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@require_multiple_services(
    [
        {
            "service_type": "chat",
            "scopes": ["chat_read", "chat_spaces_readonly"],
            "param_name": "chat_service",
        },
        {
            "service_type": "people",
            "scopes": "contacts_read",
            "param_name": "people_service",
        },
    ]
)
@handle_http_errors("search_messages", is_read_only=True, service_type="chat")
async def search_messages(
    chat_service,
    people_service,
    user_google_email: str,
    query: Optional[str] = None,
    space_id: Optional[str] = None,
    page_size: int = 25,
    time_filter: Optional[str] = None,
    max_spaces: int = 10,
) -> str:
    """
    Searches for messages in Google Chat spaces by text content and/or time range.

    Args:
        query: Optional text to search for. If omitted, only time_filter is applied.
        space_id: Optional space to restrict the search to.
        page_size: Maximum number of messages to return per space.
        time_filter: Optional filter using Chat API createTime syntax.
                     Examples:
                       'createTime > "2026-03-18T00:00:00-03:00"'
                       'createTime > "2026-03-18T00:00:00-03:00" AND createTime < "2026-03-19T00:00:00-03:00"'
        max_spaces: Maximum number of spaces to search when space_id is not provided (default 10).

    Returns:
        str: A formatted list of messages matching the search criteria.
    """
    logger.info(
        f"[search_messages] Email={user_google_email}, query_len={len(query) if query else 0}, has_time_filter={bool(time_filter)}"
    )
    if query:
        logger.debug(f"[search_messages] Query='{query}'")
    if time_filter:
        logger.debug(f"[search_messages] TimeFilter='{time_filter}'")

    # Google Chat messages.list supports time/thread filters, but not full-text
    # search. Apply only supported API filters, then filter message text below.
    filter_parts = []
    if time_filter:
        filter_parts.append(time_filter)
    filter_str = " AND ".join(filter_parts) if filter_parts else None

    search_terms = []
    if query:
        search_terms.append(f'text "{query}"')
    if time_filter:
        search_terms.append(time_filter)
    search_desc = " and ".join(search_terms) if search_terms else "all messages"

    skipped_note = ""

    # If specific space provided, search within that space
    if space_id:
        space_id = _normalize_space_resource_name(space_id)
        list_params = {
            "parent": space_id,
            "pageSize": page_size,
            "orderBy": "createTime desc",
        }
        if filter_str:
            list_params["filter"] = filter_str
        response = await _execute_chat_request(
            lambda: chat_service.spaces().messages().list(**list_params),
            request_label=f"fetching messages for {space_id}",
            retries=_SEARCH_MESSAGES_SSL_RETRIES,
        )
        space = await _execute_chat_request(
            lambda: chat_service.spaces().get(name=space_id),
            request_label=f"fetching space {space_id}",
            retries=_SEARCH_MESSAGES_SSL_RETRIES,
        )
        messages = response.get("messages", [])
        for msg in messages:
            msg["_space"] = space
        context = f"space '{space_id}'"
    else:
        # Search across accessible spaces, paging until max_spaces are listed
        spaces = []
        list_params = {"pageSize": 100}
        while True:
            spaces_response = await _execute_chat_request(
                lambda: chat_service.spaces().list(**list_params),
                request_label="listing accessible spaces",
                retries=_SEARCH_MESSAGES_SSL_RETRIES,
            )
            spaces.extend(spaces_response.get("spaces", []))
            next_page_token = spaces_response.get("nextPageToken")
            if len(spaces) >= max_spaces or not next_page_token:
                break
            list_params["pageToken"] = next_page_token
        spaces_to_search = spaces[:max_spaces]
        fetch_semaphore = asyncio.Semaphore(
            _SEARCH_MESSAGES_MAX_CONCURRENT_SPACE_FETCHES
        )

        async def fetch_space_messages(
            space: dict,
        ) -> tuple[List[dict], Optional[Exception]]:
            try:
                list_params = {
                    "parent": space.get("name"),
                    "pageSize": page_size,
                    "orderBy": "createTime desc",
                }
                if filter_str:
                    list_params["filter"] = filter_str
                response = await _execute_chat_request(
                    lambda: chat_service.spaces().messages().list(**list_params),
                    request_label=f"fetching messages for {space.get('name')}",
                    retries=_SEARCH_MESSAGES_SSL_RETRIES,
                    semaphore=fetch_semaphore,
                )
                msgs = response.get("messages", [])
                for msg in msgs:
                    msg["_space"] = space
                return msgs, None
            except HttpError as e:
                logger.debug(
                    "Skipping space %s during search: %s", space.get("name"), e
                )
                return [], e
            except ssl.SSLError as e:
                logger.warning(
                    "Skipping space %s during search after repeated SSL failures: %s",
                    space.get("name"),
                    e,
                )
                return [], e

        results = await asyncio.gather(
            *(fetch_space_messages(space) for space in spaces_to_search)
        )
        messages = []
        http_errors = []
        transient_failures = 0
        for batch, error in results:
            messages.extend(batch)
            if isinstance(error, HttpError):
                http_errors.append(error)
            elif error is not None:
                transient_failures += 1
        if spaces_to_search and transient_failures == len(spaces_to_search):
            raise TransientNetworkError(
                "A transient SSL error occurred in 'search_messages' while searching Chat spaces. "
                "Please try again shortly."
            )
        statuses = sorted({error.resp.status for error in http_errors})
        if http_errors:
            skipped_note += (
                f" Skipped {len(http_errors)} spaces due to API errors "
                f"(HTTP {', '.join(map(str, statuses))})."
            )
        if transient_failures:
            skipped_note += (
                f" Skipped {transient_failures} spaces due to repeated SSL failures."
            )
        if http_errors and len(http_errors) + transient_failures == len(results):
            if len(statuses) == 1 and not transient_failures:
                # Chat uses 403 for quota too, and only that error says to retry.
                raise next(
                    filter(is_rate_limit_or_quota_error, http_errors), http_errors[0]
                )
            raise ToolError(
                f"Could not read any of the {len(results)} spaces searched.{skipped_note}"
            )
        if len(spaces) > len(spaces_to_search) or spaces_response.get("nextPageToken"):
            context = f"the first {len(spaces_to_search)} accessible spaces"
        else:
            context = "all accessible spaces"

    # Client-side text filtering (text: operator is not supported by the API)
    if query:
        query_lower = query.lower()
        messages = [m for m in messages if query_lower in (m.get("text") or "").lower()]

    if not messages:
        return f"No messages found matching '{search_desc}' in {context}.{skipped_note}"

    # Resolve senders sequentially. The underlying googleapiclient/httplib2
    # service objects are not safe to fan out heavily and can trigger SSL churn.
    sender_lookup = {}
    for msg in messages:
        s = msg.get("sender", {})
        key = s.get("name", "")
        if key and key not in sender_lookup:
            sender_lookup[key] = s
    sender_map = {}
    for key, sender_obj in sender_lookup.items():
        sender_map[key] = await _resolve_sender(
            people_service, sender_obj, user_google_email
        )

    space_names = await _name_spaces(
        chat_service,
        people_service,
        [msg["_space"] for msg in messages if msg.get("_space")],
        user_google_email,
    )

    output = [f"Found {len(messages)} messages matching '{search_desc}' in {context}:"]
    for msg in messages:
        sender_obj = msg.get("sender", {})
        sender_key = sender_obj.get("name", "")
        sender = sender_map.get(sender_key) or await _resolve_sender(
            people_service, sender_obj, user_google_email
        )
        create_time = msg.get("createTime", "Unknown Time")
        text_content = msg.get("text", "No text content")
        space_name = space_names.get(msg.get("_space", {}).get("name"), "Unknown Space")

        # Truncate long messages
        if len(text_content) > 100:
            text_content = text_content[:100] + "..."

        rich_links = _extract_rich_links(msg)
        links_suffix = "".join(f" [linked: {url}]" for url in rich_links)
        attachments = msg.get("attachment", [])
        att_suffix = "".join(
            f" [attachment: {a.get('contentName', 'unnamed')} ({a.get('contentType', 'unknown type')})]"
            for a in attachments
        )
        summary = f"[{create_time}] {sender} in '{space_name}': {text_content}{links_suffix}{att_suffix}"
        output.append(
            f"- {' '.join(summary.split())}\n  {_format_search_message_ids(msg)}"
        )
    if skipped_note:
        output.append(skipped_note.strip())

    return "\n".join(output)


@server.tool(
    title="Create Reaction",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@require_google_service("chat", "chat_write")
@handle_http_errors("create_reaction", service_type="chat")
async def create_reaction(
    service,
    user_google_email: str,
    message_id: str,
    emoji_unicode: str,
) -> str:
    """
    Adds an emoji reaction to a Google Chat message.

    Args:
        message_id: The message resource name (e.g. spaces/X/messages/Y).
        emoji_unicode: The emoji character to react with (e.g. 👍).

    Returns:
        str: Confirmation message.
    """
    message_id = _normalize_message_resource_name(message_id)
    logger.info(f"[create_reaction] Message: '{message_id}', Emoji: '{emoji_unicode}'")

    reaction = await asyncio.to_thread(
        service.spaces()
        .messages()
        .reactions()
        .create(
            parent=message_id,
            body={"emoji": {"unicode": emoji_unicode}},
        )
        .execute
    )

    reaction_name = reaction.get("name", "")
    return f"Reacted with {emoji_unicode} on message {message_id}. Reaction ID: {reaction_name}"


@server.tool(
    title="Download Chat Attachment",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@handle_http_errors("download_chat_attachment", is_read_only=True, service_type="chat")
@require_google_service("chat", "chat_read")
async def download_chat_attachment(
    service,
    user_google_email: str,
    message_id: str,
    attachment_index: int = 0,
) -> str:
    """
    Downloads an attachment from a Google Chat message and saves it to local disk.

    In stdio mode, returns the local file path for direct access.
    In HTTP mode, returns a temporary download URL (valid for 1 hour).

    Args:
        message_id: The message resource name (e.g. spaces/X/messages/Y).
        attachment_index: Zero-based index of the attachment to download (default 0).

    Returns:
        str: Attachment metadata with either a local file path or download URL.
    """
    message_id = _normalize_message_resource_name(message_id)
    logger.info(
        f"[download_chat_attachment] Message: '{message_id}', Index: {attachment_index}"
    )

    # Fetch the message to get attachment metadata
    msg = await asyncio.to_thread(
        service.spaces().messages().get(name=message_id).execute
    )

    attachments = msg.get("attachment", [])
    if not attachments:
        return f"No attachments found on message {message_id}."

    if attachment_index < 0 or attachment_index >= len(attachments):
        return (
            f"Invalid attachment_index {attachment_index}. "
            f"Message has {len(attachments)} attachment(s) (0-{len(attachments) - 1})."
        )

    att = attachments[attachment_index]
    filename = att.get("contentName", "attachment")
    content_type = att.get("contentType", "application/octet-stream")
    source = att.get("source", "")

    # The media endpoint needs attachmentDataRef.resourceName (e.g.
    # "spaces/S/attachments/A"), NOT the attachment name which includes
    # the /messages/ segment and causes 400 errors.
    media_resource = att.get("attachmentDataRef", {}).get("resourceName", "")
    att_name = att.get("name", "")

    logger.info(
        f"[download_chat_attachment] Downloading '{filename}' ({content_type}), "
        f"source={source}, mediaResource={media_resource}, name={att_name}"
    )

    # Download the attachment binary data via the Chat API media endpoint.
    # Prefer httpx + Bearer token: MediaIoBaseDownload / AuthorizedHttp fail in
    # OAuth 2.1 (no refresh_token). The attachment's downloadUri points to
    # chat.google.com which requires browser cookies.
    if not media_resource and not att_name:
        return f"No resource name available for attachment '{filename}'."

    # Prefer attachmentDataRef.resourceName for the media endpoint
    resource_name = media_resource or att_name
    download_url = f"https://chat.googleapis.com/v1/media/{resource_name}?alt=media"

    try:
        access_token = service._http.credentials.token
        file_bytes = await download_http_url_bytes(
            download_url,
            headers={"Authorization": f"Bearer {access_token}"},
            file_name=filename,
            kind="attachment",
        )
    except FileTooLargeError as e:
        return str(e)
    except httpx.HTTPStatusError as e:
        body = (e.response.text or "")[:500]
        return (
            f"Failed to download attachment '{filename}': "
            f"HTTP {e.response.status_code} from {download_url}\n{body}"
        )
    except Exception as e:
        return f"Failed to download attachment '{filename}': {e}"

    size_bytes = len(file_bytes)
    size_kb = size_bytes / 1024

    # Stateless mode has no file storage unless GCS staging is configured.
    from auth.oauth_config import is_stateless_mode

    if is_stateless_mode() and not gcs_files_enabled():
        # 75 input bytes encode to at most 100 base64 characters; do not encode
        # the entire attachment merely to return a short preview.
        b64_preview = base64.urlsafe_b64encode(file_bytes[:75]).decode("utf-8")[:100]
        return "\n".join(
            [
                f"Attachment downloaded: {filename} ({content_type})",
                f"Size: {size_kb:.1f} KB ({size_bytes} bytes)",
                "",
                "Stateless mode: File storage disabled.",
                f"Base64 preview: {b64_preview}...",
            ]
        )

    # Save to local disk
    from core.attachment_storage import get_attachment_storage, get_attachment_url
    from core.config import get_transport_mode

    storage = get_attachment_storage()
    # The GCS backend uploads over the network, so keep it off the event loop.
    result = await asyncio.to_thread(
        storage.save_attachment_bytes,
        file_bytes=file_bytes,
        filename=filename,
        mime_type=content_type,
    )

    result_lines = [
        f"Attachment downloaded: {filename}",
        f"Type: {content_type}",
        f"Size: {size_kb:.1f} KB ({size_bytes} bytes)",
    ]

    if get_transport_mode() == "stdio":
        result_lines.append(f"\nSaved to: {result.path}")
        result_lines.append(
            "\nThe file has been saved to disk and can be accessed directly via the file path."
        )
    else:
        download_url = await asyncio.to_thread(get_attachment_url, result.file_id)
        result_lines.append(f"\nDownload URL: {download_url}")
        result_lines.append("\nThe file will expire after 1 hour.")

    logger.info(
        f"[download_chat_attachment] Saved {size_kb:.1f} KB attachment to {result.path}"
    )
    return "\n".join(result_lines)
