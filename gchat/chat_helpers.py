"""
Google Chat Helper Functions

Request execution, argument normalization, message parsing, and name
resolution for Chat senders and spaces via the People API.
"""

import asyncio
import io
import json
import logging
import mimetypes
import os
import re
import ssl
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, BinaryIO, Dict, List, Optional, Tuple

import fastmcp
from fastmcp.exceptions import ToolError
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload

from core.file_limits import get_max_file_bytes
from core.utils import (
    NotARegularFileError,
    UserInputError,
    is_path_segment,
    open_validated_file,
)

logger = logging.getLogger(__name__)

# The largest file Chat accepts as an attachment (media.upload maxSize).
_CHAT_ATTACHMENT_MAX_BYTES = 200 * 1024 * 1024
# Attachments are streamed in chunks of this size, never held whole in memory.
_CHAT_UPLOAD_CHUNK_BYTES = 5 * 1024 * 1024

_SENDER_CACHE_MAX_SIZE = 256
# Keyed per owner: People API names can include the owner's own contact labels.
_sender_name_cache: Dict[Tuple[str, str], str] = {}
_UNNAMED_SPACE_FALLBACKS = {
    "DIRECT_MESSAGE": "Direct message",
    "GROUP_CHAT": "Group chat",
}
_SPACE_NAME_MAX_MEMBERS = 3
_PEOPLE_BATCH_SIZE = 200  # people.getBatchGet limit
_MAX_CONSECUTIVE_MEMBER_LOOKUP_FAILURES = 2
_SCOPE_ERROR_REASON = "ACCESS_TOKEN_SCOPE_INSUFFICIENT"
_SPACE_SETUP_MAX_MEMBERS = 49  # spaces.setup limit, not counting the caller
_SPACE_DISPLAY_NAME_MAX_LENGTH = 128
_SEARCH_MESSAGES_RETRY_BASE_DELAY_SECONDS = 1
_MESSAGE_NAME_PATTERN = re.compile(r"spaces/([^/]+)/messages/([^/]+)")


def _cache_key(cache_owner: Optional[str], user_id: str) -> Optional[Tuple[str, str]]:
    """Return cache_owner's cache key for user_id, or None when there is no owner."""
    owner = (cache_owner or "").strip().lower()
    return (owner, user_id) if owner else None


def _cached_name(cache_owner: Optional[str], user_id: str) -> Optional[str]:
    key = _cache_key(cache_owner, user_id)
    return _sender_name_cache.get(key) if key else None


def _cache_sender(cache_owner: Optional[str], user_id: str, name: str) -> None:
    """Store a resolved sender name, evicting oldest entries if cache is full."""
    key = _cache_key(cache_owner, user_id)
    if key is None:
        return
    if len(_sender_name_cache) >= _SENDER_CACHE_MAX_SIZE:
        to_remove = list(_sender_name_cache.keys())[: _SENDER_CACHE_MAX_SIZE // 2]
        for k in to_remove:
            del _sender_name_cache[k]
    _sender_name_cache[key] = name


def _person_name(person: dict) -> Optional[str]:
    """Return a People API person's display name, falling back to their email."""
    names = person.get("names") or [{}]
    emails = person.get("emailAddresses") or [{}]
    return names[0].get("displayName") or emails[0].get("value")


async def _resolve_sender(
    people_service, sender_obj: dict, cache_owner: Optional[str] = None
) -> str:
    """Resolve a Chat message sender to a display name.

    Fast path: use displayName if the API already provided it.
    Slow path: look up the user via the People API and cache the result per cache_owner.
    """
    display_name = sender_obj.get("displayName")
    if display_name:
        return display_name

    user_id = sender_obj.get("name", "")  # e.g. "users/123456789"
    if not user_id:
        return "Unknown Sender"

    cached = _cached_name(cache_owner, user_id)
    if cached:
        return cached

    # Chat API uses "users/ID" but People API expects "people/ID"
    people_resource = user_id.replace("users/", "people/", 1)
    if people_service:
        try:
            person = await asyncio.to_thread(
                people_service.people()
                .get(resourceName=people_resource, personFields="names,emailAddresses")
                .execute
            )
            resolved = _person_name(person)
            if resolved:
                _cache_sender(cache_owner, user_id, resolved)
                return resolved
        except HttpError as e:
            logger.debug(f"People API lookup failed for {user_id}: {e}")
        except Exception as e:
            logger.debug(f"Unexpected error resolving {user_id}: {e}")

    return user_id


async def _lookup_people_names(
    people_service, user_ids: List[str], cache_owner: Optional[str] = None
) -> Dict[str, str]:
    """Resolve Chat user ids to display names with batched People API calls."""
    names = {}
    missing = []
    for user_id in user_ids:
        cached = _cached_name(cache_owner, user_id)
        if cached:
            names[user_id] = cached
        else:
            missing.append(user_id)
    for start in range(0, len(missing), _PEOPLE_BATCH_SIZE):
        chunk = missing[start : start + _PEOPLE_BATCH_SIZE]
        try:
            response = await asyncio.to_thread(
                people_service.people()
                .getBatchGet(
                    resourceNames=[
                        user_id.replace("users/", "people/", 1) for user_id in chunk
                    ],
                    personFields="names,emailAddresses",
                )
                .execute
            )
        except Exception as e:
            logger.debug(f"People API batch lookup failed: {e}")
            continue
        for entry in response.get("responses", []):
            name = _person_name(entry.get("person") or {})
            requested = entry.get("requestedResourceName")
            if name and requested:
                user_id = requested.replace("people/", "users/", 1)
                names[user_id] = name
                _cache_sender(cache_owner, user_id, name)
    return names


def _is_scope_error(error: HttpError) -> bool:
    """Return True when an HttpError carries an ACCESS_TOKEN_SCOPE_INSUFFICIENT detail."""
    details = error.error_details
    return isinstance(details, list) and any(
        isinstance(d, dict) and d.get("reason") == _SCOPE_ERROR_REASON for d in details
    )


async def _list_memberships(
    chat_service, space_name: str, limit: Optional[int] = None, **list_params
) -> List[dict]:
    """Return a space's memberships, stopping once more than limit are found."""
    memberships = []
    # Page-token requests must repeat the original pageSize.
    page_size = 100 if limit is None else min(100, limit + 1)
    params = {"parent": space_name, "pageSize": page_size, **list_params}
    while True:
        response = await asyncio.to_thread(
            chat_service.spaces().members().list(**params).execute
        )
        memberships.extend(response.get("memberships", []))
        if not response.get("nextPageToken") or (
            limit is not None and len(memberships) > limit
        ):
            return memberships
        params["pageToken"] = response["nextPageToken"]


async def _name_spaces(
    chat_service,
    people_service,
    spaces: List[dict],
    cache_owner: Optional[str] = None,
) -> Dict[str, str]:
    """Map space resource names to labels, naming unnamed spaces after their members."""
    labels = {}
    unnamed = []
    for space in spaces:
        space_name = space.get("name")
        if space_name in labels:
            continue
        if space.get("displayName"):
            labels[space_name] = space["displayName"]
        else:
            labels[space_name] = _UNNAMED_SPACE_FALLBACKS.get(
                space.get("spaceType"), "Unnamed Space"
            )
            unnamed.append(space_name)
    if not unnamed:
        return labels

    # Without the caller's id their own name would end up in every label.
    try:
        me = await asyncio.to_thread(
            people_service.people()
            .get(resourceName="people/me", personFields="metadata")
            .execute
        )
    except Exception as e:
        logger.debug(f"Could not look up the calling user: {e}")
        return labels
    if not me.get("resourceName"):
        return labels
    me_id = me["resourceName"].replace("people/", "users/", 1)

    others_by_space = {}
    consecutive_failures = 0
    for space_name in unnamed:
        try:
            memberships = await _list_memberships(chat_service, space_name)
        except HttpError as e:
            logger.debug(f"Could not list members of {space_name}: {e}")
            # Missing scope or throttling would fail every remaining space too.
            if e.resp.status == 429 or _is_scope_error(e):
                break
            continue
        except Exception as e:
            logger.debug(f"Could not list members of {space_name}: {e}")
            # Repeated network failures would make every remaining space wait too.
            consecutive_failures += 1
            if consecutive_failures >= _MAX_CONSECUTIVE_MEMBER_LOOKUP_FAILURES:
                break
            continue
        consecutive_failures = 0
        others = []
        for membership in memberships:
            member = membership.get("member", {})
            if member.get("type") == "HUMAN" and member.get("name") != me_id:
                others.append(member.get("name"))
        if others:
            others_by_space[space_name] = others

    shown_ids = []
    for others in others_by_space.values():
        for user_id in others[:_SPACE_NAME_MAX_MEMBERS]:
            if user_id not in shown_ids:
                shown_ids.append(user_id)
    people_names = await _lookup_people_names(people_service, shown_ids, cache_owner)

    for space_name, others in others_by_space.items():
        shown = others[:_SPACE_NAME_MAX_MEMBERS]
        label = ", ".join(people_names.get(user_id, user_id) for user_id in shown)
        remaining = len(others) - len(shown)
        if remaining:
            label += f" and {remaining} other{'s' if remaining > 1 else ''}"
        labels[space_name] = label
    return labels


_MEMBER_ROLE_LABELS = {
    "ROLE_MANAGER": "manager",
    "ROLE_ASSISTANT_MANAGER": "assistant manager",
    "ROLE_MEMBER": "member",
}


async def _format_space_members(
    chat_service, people_service, space_id: str, limit: int
) -> str:
    """List up to limit space members: people, apps, groups and pending invites."""
    space = await asyncio.to_thread(chat_service.spaces().get(name=space_id).execute)
    space_label = space.get("displayName") or _UNNAMED_SPACE_FALLBACKS.get(
        space.get("spaceType"), "Unnamed Space"
    )
    try:
        memberships = await _list_memberships(
            chat_service, space_id, limit, showInvited=True, showGroups=True
        )
    except HttpError as e:
        if _is_scope_error(e):
            raise ToolError(
                "Listing members needs the chat.memberships.readonly scope, which "
                "this token lacks. Re-authenticate with the default Chat scopes and "
                "retry. In service-account (domain-wide delegation) mode list_spaces "
                "does not request that scope, so member listing is unavailable there."
            ) from e
        raise

    has_more = len(memberships) > limit
    memberships = memberships[:limit]
    user_ids = [
        m["member"]["name"]
        for m in memberships
        if m.get("member", {}).get("type") == "HUMAN" and m["member"].get("name")
    ]
    people_names = await _lookup_people_names(people_service, user_ids)

    count = (
        f"first {len(memberships)} shown, more exist (raise page_size to see more)"
        if has_more
        else str(len(memberships))
    )
    lines = [f"Members of '{space_label}' (ID: {space_id}): {count}"]
    for membership in memberships:
        role = _MEMBER_ROLE_LABELS.get(membership.get("role"), "unknown")
        state = membership.get("state")
        suffix = ", invited" if state == "INVITED" else ""
        if "groupMember" in membership:
            group_id = membership["groupMember"].get("name", "")
            lines.append(f"- Group {group_id}" + (" (invited)" if suffix else ""))
            continue
        member = membership.get("member", {})
        member_id = member.get("name", "")
        name = (
            people_names.get(member_id)
            or member.get("displayName")
            or member_id
            or "Unknown"
        )
        kind = " [app]" if member.get("type") == "BOT" else ""
        detail = (
            f"{role}{suffix}" if name == member_id else f"{member_id}, {role}{suffix}"
        )
        lines.append(f"- {name}{kind} ({detail})")
    return "\n".join(lines)


def _none_if_null_sentinel(value: Optional[str]) -> Optional[str]:
    """Map the literal "null"/"None" some clients send for an omitted arg to None."""
    if value is not None and value.strip().lower() in ("null", "none"):
        return None
    return value


def _none_if_blank(value: Optional[str]) -> Optional[str]:
    """Treat a null sentinel or whitespace-only string as an omitted arg."""
    value = _none_if_null_sentinel(value)
    return value if value and value.strip() else None


def _normalize_space_resource_name(space_id: str) -> str:
    """Return spaces/<id> for a space resource name or a bare space ID."""
    value = space_id.strip().removeprefix("spaces/")
    if not is_path_segment(value):
        raise UserInputError(
            f"Invalid space_id '{space_id}'. Expected spaces/X or a bare space ID X."
        )
    return f"spaces/{value}"


def _normalize_message_resource_name(
    message_name: str, label: str = "message_id"
) -> str:
    """Return message_name if it is spaces/X/messages/Y with safe X and Y."""
    match = _MESSAGE_NAME_PATTERN.fullmatch(message_name)
    if match is None or not all(map(is_path_segment, match.groups())):
        raise UserInputError(
            f"Invalid {label} '{message_name}'. "
            "Expected the full resource name, e.g. spaces/X/messages/Y."
        )
    return message_name


async def _get_chat_message_json(
    chat_service: Any, space_id: str, message_id: str
) -> str:
    """Return message_id, which must be in space_id, as the full message JSON."""
    name = _normalize_message_resource_name(message_id)
    if name.split("/messages/", 1)[0] != space_id:
        raise UserInputError("message_id must belong to space_id.")
    message = await _execute_chat_request(
        lambda: chat_service.spaces().messages().get(name=name),
        request_label="get_messages detail",
    )
    return json.dumps(message, ensure_ascii=False)


async def _execute_chat_request(
    request_factory,
    *,
    request_label: str,
    retries: int = 1,
    semaphore: Optional[asyncio.Semaphore] = None,
):
    """Execute a Chat API request in a worker thread with optional SSL retries."""
    for attempt in range(retries):
        try:
            if semaphore is None:
                return await asyncio.to_thread(lambda: request_factory().execute())
            async with semaphore:
                return await asyncio.to_thread(lambda: request_factory().execute())
        except ssl.SSLError as e:
            if attempt == retries - 1:
                raise
            delay = _SEARCH_MESSAGES_RETRY_BASE_DELAY_SECONDS * (2**attempt)
            logger.warning(
                "[search_messages] SSL error during %s on attempt %s/%s: %s. Retrying in %s seconds.",
                request_label,
                attempt + 1,
                retries,
                e,
                delay,
            )
            await asyncio.sleep(delay)


def _extract_rich_links(msg: dict) -> List[str]:
    """Extract URLs from RICH_LINK annotations (smart chips).

    When a user pastes a Google Workspace URL in Chat and it renders as a
    smart chip, the URL is NOT in the text field; it's only available in
    the annotations array as a RICH_LINK with richLinkMetadata.uri.
    """
    text = msg.get("text", "")
    urls = []
    for ann in msg.get("annotations", []):
        if ann.get("type") == "RICH_LINK":
            uri = ann.get("richLinkMetadata", {}).get("uri", "")
            if uri and uri not in text:
                urls.append(uri)
    return urls


def _validate_space_target(
    space_id: Optional[str],
    message_name: Optional[str],
    create_space_name: Optional[str],
    member_emails: List[str],
    thread_name: Optional[str],
) -> None:
    """Require exactly one message target: an existing space or a space to create."""
    if create_space_name is not None:
        if space_id or message_name is not None or thread_name:
            raise UserInputError(
                "create_space_name cannot be combined with space_id, message_name "
                "or thread_name: a new space has no existing messages or threads "
                "to target."
            )
        if len(create_space_name) > _SPACE_DISPLAY_NAME_MAX_LENGTH:
            raise UserInputError(
                f"create_space_name is limited to {_SPACE_DISPLAY_NAME_MAX_LENGTH} "
                "characters."
            )
        invalid = [e for e in member_emails if "@" not in e]
        if invalid:
            raise UserInputError(
                f"member_emails must be email addresses of people: {', '.join(invalid)}"
            )
        if len(member_emails) > _SPACE_SETUP_MAX_MEMBERS:
            raise UserInputError(
                f"A new space can start with at most {_SPACE_SETUP_MAX_MEMBERS} "
                f"members besides you; {len(member_emails)} were given."
            )
    elif space_id is None:
        raise UserInputError(
            "space_id is required (find it with list_spaces); use "
            "create_space_name only to create a new space."
        )
    elif member_emails:
        raise UserInputError(
            "member_emails is only used with create_space_name, when creating a space."
        )


def _clean_emails(member_emails: Optional[List[str]], caller_email: str) -> List[str]:
    """Drop blanks, a users/ prefix, duplicates and the caller from member emails."""
    seen = {caller_email.strip().lower()}
    emails = []
    for email in member_emails or []:
        email = (email or "").strip().removeprefix("users/")
        if email and email.lower() not in seen:
            seen.add(email.lower())
            emails.append(email)
    return emails


async def _setup_space(
    chat_service, display_name: str, member_emails: List[str]
) -> Tuple[str, str]:
    """Create a named space via spaces.setup; return its ID and a result note."""
    body = {
        "space": {"spaceType": "SPACE", "displayName": display_name},
        "requestId": str(uuid.uuid4()),
    }
    if member_emails:
        body["memberships"] = [
            {"member": {"name": f"users/{email}", "type": "HUMAN"}}
            for email in member_emails
        ]
    setup = chat_service.spaces().setup
    try:
        try:
            space = await asyncio.to_thread(setup(body=body).execute)
        except OSError as e:
            # The same requestId makes the retry return a space the first call created.
            logger.warning(f"spaces.setup interrupted ({e}); retrying with requestId")
            space = await asyncio.to_thread(setup(body=body).execute)
    except OSError as e:
        raise ToolError(
            f"Creating space '{display_name}' was interrupted twice ({e}), so it "
            "may already exist. Check list_spaces before retrying."
        ) from e
    except HttpError as e:
        if _is_scope_error(e):
            raise ToolError(
                "Creating a space needs the chat.spaces scope, which this token "
                "lacks. Re-authenticate with the default Chat scopes and retry."
            ) from e
        raise
    space_id = space["name"]
    note = (
        f"Created space '{space.get('displayName', display_name)}' (ID: {space_id}).\n"
    )
    if member_emails:
        note += (
            f"Requested {len(member_emails)} member(s); Chat skips people you "
            f"cannot add, so check with list_spaces(space_id='{space_id}').\n"
        )
    return space_id, note


async def _create_message(chat_service, request_params: dict, created_space: bool):
    """Create a message; when its space was just created, name that space on failure."""
    try:
        return await asyncio.to_thread(
            chat_service.spaces().messages().create(**request_params).execute
        )
    except HttpError as e:
        if not created_space:
            raise
        space_id = request_params["parent"]
        raise ToolError(
            f"Created space '{space_id}', but sending the message failed: "
            f"{getattr(e, 'reason', None) or e}. Retry with space_id='{space_id}'."
        ) from e
    except OSError as e:
        if not created_space:
            raise
        space_id = request_params["parent"]
        raise ToolError(
            f"Created space '{space_id}', but the message send was interrupted "
            f"({e}), so it may or may not have been delivered. Check the space, "
            f"then retry with space_id='{space_id}' if needed."
        ) from e


async def _pin_message(chat_service, space_id: str, message_name: str) -> str:
    """Pin a message, returning a one-line outcome; failures are reported, not raised."""
    try:
        pin = await asyncio.to_thread(
            chat_service.spaces()
            .messagePins()
            .create(parent=space_id, body={"message": message_name})
            .execute
        )
    except HttpError as e:
        if e.resp.status == 409:
            return "Already pinned."
        logger.warning(f"Pinning '{message_name}' failed: {e}")
        if _is_scope_error(e):
            return (
                "Pin failed (message was still delivered): pinning needs the "
                "chat.spaces scope, which this token lacks."
            )
        reason = getattr(e, "reason", None) or str(e)
        return f"Pin failed (message was still delivered): {reason}"
    except Exception as e:
        logger.warning(f"Pinning '{message_name}' failed unexpectedly: {e}")
        return f"Pin failed (message was still delivered): {e}"
    return f"Pinned. Pin ID: {pin.get('name', '')}"


def _format_search_message_ids(message: dict) -> str:
    identifiers = (
        ("space_id", message.get("_space", {}).get("name")),
        ("message_id", message.get("name")),
        ("thread_id", message.get("thread", {}).get("name")),
    )
    return " ".join(f"[{label}: {value}]" for label, value in identifiers if value)


def _validate_space_target(
    space_id: Optional[str],
    message_name: Optional[str],
    create_space_name: Optional[str],
    member_emails: List[str],
    thread_name: Optional[str],
) -> None:
    """Require exactly one message target: an existing space or a space to create."""
    if create_space_name is not None:
        if space_id or message_name is not None or thread_name:
            raise UserInputError(
                "create_space_name cannot be combined with space_id, message_name "
                "or thread_name: a new space has no existing messages or threads "
                "to target."
            )
        if len(create_space_name) > _SPACE_DISPLAY_NAME_MAX_LENGTH:
            raise UserInputError(
                f"create_space_name is limited to {_SPACE_DISPLAY_NAME_MAX_LENGTH} "
                "characters."
            )
        invalid = [e for e in member_emails if "@" not in e]
        if invalid:
            raise UserInputError(
                f"member_emails must be email addresses of people: {', '.join(invalid)}"
            )
        if len(member_emails) > _SPACE_SETUP_MAX_MEMBERS:
            raise UserInputError(
                f"A new space can start with at most {_SPACE_SETUP_MAX_MEMBERS} "
                f"members besides you; {len(member_emails)} were given."
            )
    elif space_id is None:
        raise UserInputError(
            "space_id is required (find it with list_spaces); use "
            "create_space_name only to create a new space."
        )
    elif member_emails:
        raise UserInputError(
            "member_emails is only used with create_space_name, when creating a space."
        )


def _clean_emails(member_emails: Optional[List[str]], caller_email: str) -> List[str]:
    """Drop blanks, a users/ prefix, duplicates and the caller from member emails."""
    seen = {caller_email.strip().lower()}
    emails = []
    for email in member_emails or []:
        email = (email or "").strip().removeprefix("users/")
        if email and email.lower() not in seen:
            seen.add(email.lower())
            emails.append(email)
    return emails


def _chat_error_detail(error: Exception) -> str:
    if fastmcp.settings.mask_error_details:
        if isinstance(error, HttpError):
            return f"HTTP {error.resp.status}"
        return "network error" if isinstance(error, OSError) else "unexpected error"
    return getattr(error, "reason", None) or str(error)


async def _setup_space(
    chat_service, display_name: str, member_emails: List[str]
) -> Tuple[str, str]:
    """Create a named space via spaces.setup; return its ID and a result note."""
    body = {
        "space": {"spaceType": "SPACE", "displayName": display_name},
        "requestId": str(uuid.uuid4()),
    }
    if member_emails:
        body["memberships"] = [
            {"member": {"name": f"users/{email}", "type": "HUMAN"}}
            for email in member_emails
        ]
    setup = chat_service.spaces().setup
    try:
        try:
            space = await asyncio.to_thread(setup(body=body).execute)
        except OSError:
            # The same requestId makes the retry return a space the first call created.
            logger.warning("spaces.setup interrupted, retrying with requestId")
            space = await asyncio.to_thread(setup(body=body).execute)
    except OSError as e:
        raise ToolError(
            f"Creating space '{display_name}' was interrupted twice ({_chat_error_detail(e)}), so it "
            "may already exist. Check list_spaces before retrying."
        ) from e
    except HttpError as e:
        if _is_scope_error(e):
            raise ToolError(
                "Creating a space needs the chat.spaces scope, which this token "
                "lacks. Re-authenticate with the default Chat scopes and retry."
            ) from e
        raise
    except Exception as e:
        if not fastmcp.settings.mask_error_details:
            raise
        raise ToolError("Space setup failed. Check list_spaces before retrying.") from e
    space_id = space["name"]
    note = (
        f"Created space '{space.get('displayName', display_name)}' (ID: {space_id}).\n"
    )
    if member_emails:
        note += (
            f"Requested {len(member_emails)} member(s); Chat skips people you "
            f"cannot add, so check with list_spaces(space_id='{space_id}').\n"
        )
    return space_id, note


async def _create_message(chat_service, request_params: dict, created_space: bool):
    """Create a message; when its space was just created, name that space on failure."""
    try:
        return await asyncio.to_thread(
            chat_service.spaces().messages().create(**request_params).execute
        )
    except HttpError as e:
        if not created_space:
            raise
        space_id = request_params["parent"]
        raise ToolError(
            f"Created space '{space_id}', but sending the message failed: "
            f"{_chat_error_detail(e)}. Retry with space_id='{space_id}'."
        ) from e
    except Exception as e:
        if not created_space:
            if fastmcp.settings.mask_error_details:
                raise ToolError(
                    "Send interrupted. Check the space before retrying."
                ) from e
            raise
        space_id = request_params["parent"]
        raise ToolError(
            f"Created space '{space_id}', but the message send was interrupted "
            f"({_chat_error_detail(e)}), so it may or may not have been delivered. Check the space, "
            f"then retry with space_id='{space_id}' if needed."
        ) from e


async def _pin_message(chat_service, space_id: str, message_name: str) -> str:
    """Pin a message, returning a one-line outcome; failures are reported, not raised."""
    try:
        pin = await asyncio.to_thread(
            chat_service.spaces()
            .messagePins()
            .create(parent=space_id, body={"message": message_name})
            .execute
        )
    except HttpError as e:
        if e.resp.status == 409:
            return "Already pinned."
        logger.warning("Pinning failed with HTTP %s", e.resp.status)
        if _is_scope_error(e):
            return (
                "Pin failed (message was still delivered): pinning needs the "
                "chat.spaces scope, which this token lacks."
            )
        return f"Pin failed (message was still delivered): {_chat_error_detail(e)}"
    except Exception as e:
        logger.warning("Pinning failed with %s", type(e).__name__)
        return f"Pin failed (message was still delivered): {_chat_error_detail(e)}"
    return f"Pinned. Pin ID: {pin.get('name', '')}"


def _chat_attachment_limit() -> int:
    """Return the byte cap for one attachment: Chat's own, or the server's if lower."""
    server_cap = get_max_file_bytes()
    if server_cap:
        return min(server_cap, _CHAT_ATTACHMENT_MAX_BYTES)
    return _CHAT_ATTACHMENT_MAX_BYTES


class _CheckedSizeReader(io.RawIOBase):
    """Read-only view of an open file, cut at the size it had when checked.

    A resumable upload declares the size it measured up front but slices each
    chunk by reading the stream, so bytes a file gained afterwards would go out
    past the declared length. Reads through this view stop at the checked size,
    and a file that shrank fails the upload instead of sending short. Closing
    the view closes the file.
    """

    def __init__(self, handle: BinaryIO, size: int):
        super().__init__()
        self._handle = handle
        self._size = size
        self._pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: self._size}
        self._pos = max(0, base[whence] + offset)
        return self._pos

    def tell(self) -> int:
        return self._pos

    def readinto(self, buffer) -> int:
        wanted = min(len(buffer), self._size - self._pos)
        if wanted <= 0:
            return 0
        self._handle.seek(self._pos)
        data = self._handle.read(wanted)
        if len(data) < wanted:
            raise OSError("File shrank while being attached.")
        buffer[: len(data)] = data
        self._pos += len(data)
        return len(data)

    def close(self) -> None:
        self._handle.close()
        super().close()


# One file to attach: its name, MIME type and open view.
_OpenAttachment = Tuple[str, str, _CheckedSizeReader]


def _open_chat_attachments(paths: List[str], limit: int) -> List[_OpenAttachment]:
    """Open every local file to attach, as (filename, MIME type, open view).

    Each path goes through the server's local file policy (``ALLOWED_FILE_DIRS``
    and the blocked locations) and the byte cap, and each view is cut at the
    size that was checked. A path is used as given, since whitespace can be
    part of a file name: only a blank path is refused. If one path fails, the
    files already opened are closed before the error is raised.
    """
    opened: List[_OpenAttachment] = []
    try:
        for index, path in enumerate(paths):
            label = f"attachment_paths[{index}]"
            if not path or not path.strip():
                raise UserInputError(f"{label} is empty.")
            try:
                handle = open_validated_file(path)
            except NotARegularFileError:
                raise UserInputError(f"{label} is not a regular file.") from None
            except (OSError, ValueError) as exc:
                raise UserInputError(f"{label} cannot be attached: {exc}") from None
            filename = Path(handle.name).name
            mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            size = os.fstat(handle.fileno()).st_size
            opened.append((filename, mime_type, _CheckedSizeReader(handle, size)))
            if size > limit:
                raise UserInputError(f"{label} is larger than {limit} bytes.")
    except BaseException:
        for _, _, view in opened:
            view.close()
        raise
    return opened


def _upload_chat_attachment(
    service: Any,
    space_id: str,
    filename: str,
    mime_type: str,
    view: _CheckedSizeReader,
) -> Dict[str, Any]:
    """Upload one opened file to space_id in resumable chunks (blocking)."""
    media = MediaIoBaseUpload(
        view,
        mimetype=mime_type,
        chunksize=_CHAT_UPLOAD_CHUNK_BYTES,
        resumable=True,
    )
    request = service.media().upload(
        parent=space_id, body={"filename": filename}, media_body=media
    )
    return request.execute()


@asynccontextmanager
async def _checked_chat_attachments(
    paths: Optional[List[str]],
) -> AsyncIterator[List[_OpenAttachment]]:
    """Check and open every file to attach, and close them all on the way out.

    Entered before anything is sent to Chat, so a bad path fails the call with
    no space created and nothing uploaded.
    """
    opened: List[_OpenAttachment] = []
    if paths:
        opened = await asyncio.to_thread(
            _open_chat_attachments, paths, _chat_attachment_limit()
        )
    try:
        yield opened
    finally:
        for _, _, view in opened:
            view.close()


async def _upload_chat_attachments(
    service: Any, space_id: str, opened: List[_OpenAttachment], created_space: bool
) -> List[Dict[str, Any]]:
    """Upload opened files to space_id and return them as a message's attachment list.

    The files are sent one at a time in resumable chunks, so memory holds a
    chunk rather than whole files, and each request is built and executed in a
    worker thread. When the space was just created, a failure names that space.
    """
    attachments = []
    for index, (filename, mime_type, view) in enumerate(opened):
        try:
            response = await asyncio.to_thread(
                _upload_chat_attachment, service, space_id, filename, mime_type, view
            )
        except Exception as e:
            if not created_space:
                raise
            raise ToolError(
                f"Created space '{space_id}', but uploading attachment_paths[{index}] "
                f"failed: {_chat_error_detail(e)}. The message was not sent. Retry "
                f"with space_id='{space_id}'."
            ) from e
        attachments.append({"attachmentDataRef": response["attachmentDataRef"]})
    return attachments
