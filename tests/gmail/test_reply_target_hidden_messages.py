"""Automatic reply-target selection skips Trash and Spam, as Gmail web does.

The fixture replays the header shapes of an anonymized real thread whose four
newest messages were in Trash, mixing Outlook, Spark and Gmail clients.
"""

from typing import Any
from unittest.mock import Mock

import pytest

from gmail.gmail_helpers import _skipped_hidden_note
from gmail.gmail_tools import _fetch_thread_reply_context

OUTLOOK_MOBILE = "DB8P000MB0000.EURP000.PROD.OUTLOOK.COM"
OUTLOOK_DESKTOP = "PR3P000MB0000.EURP000.PROD.OUTLOOK.COM"
SENDER = "Parent Sender <parent@example.com>"
OWNER = "Account Owner <owner@example.com>"


def _msg(
    gmail_id: str,
    message_id: str,
    date: str,
    labels: list[str],
    *,
    from_value: str,
    id_header: str = "Message-ID",
) -> dict[str, Any]:
    return {
        "id": gmail_id,
        "labelIds": labels,
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                {"name": "From", "value": from_value},
                {"name": "Date", "value": date},
                {"name": id_header, "value": message_id},
            ],
            "parts": [{"mimeType": "text/plain"}, {"mimeType": "text/html"}],
        },
    }


def _incident_thread() -> list[dict[str, Any]]:
    """The thread as it stood when the mis-targeted reply was sent."""
    inbox = ["IMPORTANT", "CATEGORY_PERSONAL"]
    return [
        _msg(
            "m00",
            f"<A0@{OUTLOOK_MOBILE}>",
            "Sun, 8 Feb 2026 12:59:17 +0000",
            inbox,
            from_value=SENDER,
        ),
        _msg(
            "m01",
            f"<A1@{OUTLOOK_MOBILE}>",
            "Sun, 8 Feb 2026 13:22:34 +0000",
            inbox,
            from_value=SENDER,
        ),
        _msg(
            "m02",
            "<00000000-0000-0000-0000-000000000002@Spark>",
            "Sun, 8 Feb 2026 16:19:44 +0200",
            ["SENT"],
            from_value=OWNER,
        ),
        _msg(
            "m03",
            f"<A3@{OUTLOOK_MOBILE}>",
            "Sun, 8 Feb 2026 14:32:30 +0000",
            inbox + ["TRASH"],
            from_value=SENDER,
        ),
        _msg(
            "m04",
            "<00000000-0000-0000-0000-000000000004@Spark>",
            "Sun, 8 Feb 2026 16:35:20 +0200",
            ["TRASH", "SENT"],
            from_value=OWNER,
        ),
        _msg(
            "m05",
            f"<B5@{OUTLOOK_DESKTOP}>",
            "Fri, 20 Nov 2026 13:33:02 +0000",
            inbox,
            from_value=SENDER,
        ),
        _msg(
            "m06",
            f"<B6@{OUTLOOK_DESKTOP}>",
            "Fri, 20 Nov 2026 13:50:51 +0000",
            inbox,
            from_value=SENDER,
        ),
        _msg(
            "m07",
            f"<B7@{OUTLOOK_DESKTOP}>",
            "Fri, 20 Nov 2026 15:58:20 +0000",
            inbox,
            from_value=SENDER,
        ),
        _msg(
            "m08",
            "<00000000-0000-0000-0000-000000000008@Spark>",
            "Fri, 27 Nov 2026 17:54:07 +0200",
            ["TRASH", "SENT"],
            from_value=OWNER,
        ),
        _msg(
            "m09",
            f"<C9@{OUTLOOK_MOBILE}>",
            "Fri, 27 Nov 2026 18:12:46 +0000",
            inbox + ["TRASH"],
            from_value=SENDER,
        ),
        _msg(
            "m10",
            "<CAAAAAAA-0010@mail.gmail.com>",
            "Sat, 28 Nov 2026 09:43:44 +0000",
            ["TRASH", "SENT"],
            from_value=OWNER,
            id_header="Message-Id",
        ),
        _msg(
            "m11",
            f"<C11@{OUTLOOK_MOBILE}>",
            "Sat, 28 Nov 2026 09:55:36 +0000",
            inbox + ["TRASH"],
            from_value=SENDER,
        ),
    ]


def _service(messages: list[dict[str, Any]]) -> Mock:
    service = Mock()
    service.users.return_value.threads.return_value.get.return_value.execute.return_value = {
        "messages": messages
    }
    return service


def _untrashed(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for message in messages:
        message["labelIds"] = [x for x in message["labelIds"] if x != "TRASH"]
    return messages


@pytest.mark.asyncio
async def test_newer_trashed_messages_are_skipped_and_counted() -> None:
    context = await _fetch_thread_reply_context(_service(_incident_thread()), "t1")

    assert context["target"]["message_id"] == f"<B7@{OUTLOOK_DESKTOP}>"
    # m03/m04 are older than the target, so only the four after it count.
    assert context["skipped_hidden"] == 4
    note = _skipped_hidden_note(context)
    assert "skipped 4 newer" in note
    assert "in_reply_to" in note


@pytest.mark.asyncio
async def test_restored_thread_targets_latest_message_across_clients() -> None:
    context = await _fetch_thread_reply_context(
        _service(_untrashed(_incident_thread())), "t1"
    )

    assert context["target"]["message_id"] == f"<C11@{OUTLOOK_MOBILE}>"
    # Gmail's own "Message-Id" spelling is read like "Message-ID".
    assert "<CAAAAAAA-0010@mail.gmail.com>" in context["message_ids"]
    assert context["skipped_hidden"] == 0
    assert _skipped_hidden_note(context) == ""


@pytest.mark.asyncio
async def test_spam_is_skipped_like_trash() -> None:
    messages = _untrashed(_incident_thread())
    messages[-1]["labelIds"] = ["SPAM"]

    context = await _fetch_thread_reply_context(_service(messages), "t1")

    assert context["target"]["message_id"] == "<CAAAAAAA-0010@mail.gmail.com>"
    assert context["skipped_hidden"] == 1


@pytest.mark.asyncio
async def test_explicit_in_reply_to_reports_nothing_skipped() -> None:
    context = await _fetch_thread_reply_context(
        _service(_incident_thread()), "t1", in_reply_to=f"<C11@{OUTLOOK_MOBILE}>"
    )

    assert context["target"]["message_id"] == f"<C11@{OUTLOOK_MOBILE}>"
    assert context["skipped_hidden"] == 0


@pytest.mark.asyncio
async def test_drafts_after_target_are_not_counted_as_hidden() -> None:
    messages = _untrashed(_incident_thread())
    messages.append(
        _msg(
            "m12",
            "<draft@example.com>",
            "Sat, 28 Nov 2026 10:00:00 +0000",
            ["DRAFT"],
            from_value=OWNER,
        )
    )

    context = await _fetch_thread_reply_context(_service(messages), "t1")

    assert context["target"]["message_id"] == f"<C11@{OUTLOOK_MOBILE}>"
    assert context["skipped_hidden"] == 0
