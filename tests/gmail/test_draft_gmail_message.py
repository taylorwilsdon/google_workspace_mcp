import base64
from collections.abc import Awaitable, Callable
from email import policy
from email.parser import BytesParser
import os
from pathlib import Path
import ssl
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from contextlib import asynccontextmanager

from fastmcp.exceptions import ToolError
from googleapiclient.errors import HttpError
import httplib2
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

import gmail.gmail_tools as gmail_tools
from core.utils import UserInputError
from gmail.gmail_tools import (
    draft_gmail_message,
    send_gmail_message,
    _resolve_url_attachments,
    _try_read_local_attachment,
)
from tests.conftest import FileRace


def _unwrap(tool):
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _thread_response(*message_ids):
    messages = []
    ancestors = []
    for message_id in message_ids:
        headers = [{"name": "Message-ID", "value": message_id}]
        if ancestors:
            headers.extend(
                [
                    {"name": "In-Reply-To", "value": ancestors[-1]},
                    {"name": "References", "value": " ".join(ancestors)},
                ]
            )
        messages.append({"payload": {"headers": headers}})
        ancestors.append(message_id)
    return {"messages": messages}


def _encode_part(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode()


def _thread_message(
    message_id: str,
    *,
    subject: str = "Meeting tomorrow",
    from_value: str = "sender@example.com",
    reply_to: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    to_value: str = "user@example.com",
    cc_value: str | None = None,
    date: str = "Fri, 28 Mar 2026 10:00:00 -0400",
    text: str | None = None,
    html: str | None = None,
):
    headers = [
        {"name": "Message-ID", "value": message_id},
        {"name": "Subject", "value": subject},
        {"name": "From", "value": from_value},
        {"name": "To", "value": to_value},
        {"name": "Date", "value": date},
    ]
    if reply_to:
        headers.append({"name": "Reply-To", "value": reply_to})
    if in_reply_to:
        headers.append({"name": "In-Reply-To", "value": in_reply_to})
    if references:
        headers.append({"name": "References", "value": references})
    if cc_value:
        headers.append({"name": "Cc", "value": cc_value})

    payload = {"headers": headers}
    parts = []
    if text is not None:
        parts.append({"mimeType": "text/plain", "body": {"data": _encode_part(text)}})
    if html is not None:
        parts.append({"mimeType": "text/html", "body": {"data": _encode_part(html)}})
    if parts:
        payload["mimeType"] = "multipart/alternative"
        payload["parts"] = parts

    return {"payload": payload}


class _FakeStreamResponse:
    def __init__(self, status_code=200, headers=None, chunks=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks or []

    async def aiter_bytes(self, chunk_size=0):
        for chunk in self._chunks:
            yield chunk


def _mock_stream_response(response):
    @asynccontextmanager
    async def _stream(_url, **_kwargs):
        yield response

    return _stream


def _parse_raw_message(raw_message: str):
    return BytesParser(policy=policy.default).parsebytes(
        base64.urlsafe_b64decode(raw_message)
    )


def _unfold(value: str) -> str:
    """Collapse the CRLF+TAB folds the web builder puts in References."""
    return " ".join(value.split())


def _mock_gmail_service():
    """Return a Gmail service double with the account's default Send-As entry."""
    service = Mock()
    service.users.return_value.settings.return_value.sendAs.return_value.list.return_value.execute.return_value = {
        "sendAs": [
            {
                "sendAsEmail": "user@example.com",
                "displayName": "Example User",
                "replyToAddress": "",
                "signature": "",
                "isPrimary": True,
                "isDefault": True,
                "treatAsAlias": False,
                "verificationStatus": "accepted",
            }
        ]
    }
    return service


def _default_alias_send_as_response():
    """Return realistic Send-As settings with a non-primary default alias."""
    return {
        "sendAs": [
            {
                "sendAsEmail": "primary@example.com",
                "displayName": "Example User",
                "replyToAddress": "",
                "signature": "<div>Primary signature</div>",
                "isPrimary": True,
                "isDefault": False,
                "treatAsAlias": False,
                "verificationStatus": "accepted",
            },
            {
                "sendAsEmail": "default.alias@example.com",
                "displayName": "Example User",
                "replyToAddress": "",
                "signature": "<div>Default alias signature</div>",
                "isPrimary": False,
                "isDefault": True,
                "treatAsAlias": True,
                "verificationStatus": "accepted",
            },
        ]
    }


@pytest.mark.asyncio
async def test_draft_gmail_message_reports_actual_attachment_count(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALLOWED_FILE_DIRS", str(tmp_path))
    attachment_path = tmp_path / "sample.txt"
    attachment_path.write_text("hello attachment", encoding="utf-8")

    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft123"}

    result = await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Attachment test",
        body="Please see attached.",
        attachments=[{"path": str(attachment_path)}],
        include_signature=False,
    )

    assert "Draft created with 1 attachment(s)! Draft ID: draft123" in result

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    raw_bytes = base64.urlsafe_b64decode(raw_message)

    assert b"Content-Disposition: attachment;" in raw_bytes
    assert b"sample.txt" in raw_bytes


@pytest.mark.asyncio
async def test_draft_gmail_message_raises_when_no_attachments_are_added(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ALLOWED_FILE_DIRS", str(tmp_path))
    missing_path = tmp_path / "missing.txt"

    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft123"}

    with pytest.raises(UserInputError, match="No valid attachments were added"):
        await _unwrap(draft_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            subject="Attachment test",
            body="Please see attached.",
            attachments=[{"path": str(missing_path)}],
            include_signature=False,
        )


@pytest.mark.asyncio
async def test_draft_gmail_message_refuses_attachment_swapped_for_outside_link(
    file_race: FileRace,
) -> None:
    attachment_path = file_race.link_out("sample.txt")
    mock_service = _mock_gmail_service()
    create = mock_service.users.return_value.drafts.return_value.create

    with pytest.raises(UserInputError, match="No valid attachments were added"):
        await _unwrap(draft_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            subject="Attachment test",
            body="Please see attached.",
            attachments=[{"path": str(attachment_path)}],
            include_signature=False,
        )

    create.assert_not_called()


@pytest.mark.asyncio
async def test_draft_gmail_message_surfaces_guidance_for_paths_outside_allowed_dirs(
    tmp_path, monkeypatch
):
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    blocked_dir = tmp_path / "blocked"
    blocked_dir.mkdir()
    blocked_path = blocked_dir / "sample.txt"
    blocked_path.write_text("hello attachment", encoding="utf-8")
    monkeypatch.setenv("ALLOWED_FILE_DIRS", str(allowed_dir))

    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft123"}

    with pytest.raises(UserInputError) as exc_info:
        await _unwrap(draft_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            subject="Attachment test",
            body="Please see attached.",
            attachments=[{"path": str(blocked_path)}],
            include_signature=False,
        )

    message = str(exc_info.value)
    assert "No valid attachments were added" in message
    assert "permitted directories" in message
    assert "external mounts such as /run/media may be blocked" in message
    assert str(blocked_path) in message


@pytest.mark.asyncio
async def test_draft_gmail_message_appends_gmail_signature_html():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_sig"}
    mock_service.users().settings().sendAs().list().execute.return_value = {
        "sendAs": [
            {
                "sendAsEmail": "user@example.com",
                "isPrimary": True,
                "signature": "<div>Best,<br>Alice</div>",
            }
        ]
    }

    result = await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Signature test",
        body="<p>Hello</p>",
        body_format="html",
        include_signature=True,
    )

    assert "Draft created! Draft ID: draft_sig" in result

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    raw_text = base64.urlsafe_b64decode(raw_message).decode("utf-8", errors="ignore")

    assert "<p>Hello</p>" in raw_text
    assert "Best,<br>Alice" in raw_text
    assert "gmail_signature" in raw_text


@pytest.mark.asyncio
async def test_draft_gmail_message_uses_default_send_as_alias_and_signature():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {
        "id": "draft_default_alias"
    }
    list_mock = mock_service.users().settings().sendAs().list
    list_mock.return_value.execute.return_value = _default_alias_send_as_response()

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="primary@example.com",
        to="recipient@example.com",
        subject="Default alias test",
        body="<p>Hello</p>",
        body_format="html",
        include_signature=True,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    parsed = _parse_raw_message(raw_message)
    raw_text = base64.urlsafe_b64decode(raw_message).decode("utf-8", errors="ignore")

    assert parsed["From"].addresses[0].addr_spec == "default.alias@example.com"
    assert "Default alias signature" in raw_text
    assert "Primary signature" not in raw_text
    list_mock.assert_called_once_with(userId="me")


@pytest.mark.asyncio
async def test_draft_gmail_message_uses_default_send_as_alias_when_signature_disabled():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {
        "id": "draft_default_alias_no_signature"
    }
    list_mock = mock_service.users().settings().sendAs().list
    list_mock.return_value.execute.return_value = _default_alias_send_as_response()

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="primary@example.com",
        to="recipient@example.com",
        subject="Default alias without signature",
        body="<p>Hello</p>",
        body_format="html",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    parsed = _parse_raw_message(raw_message)
    raw_text = base64.urlsafe_b64decode(raw_message).decode("utf-8", errors="ignore")

    assert parsed["From"].addresses[0].addr_spec == "default.alias@example.com"
    assert "Default alias signature" not in raw_text
    list_mock.assert_called_once_with(userId="me")


@pytest.mark.asyncio
async def test_draft_gmail_message_threaded_reply_uses_default_alias_and_signature():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {
        "id": "draft_threaded_default_alias"
    }
    list_mock = mock_service.users().settings().sendAs().list
    list_mock.return_value.execute.return_value = _default_alias_send_as_response()
    mock_service.users().threads().get().execute.return_value = _thread_response(
        "<msg1@example.com>",
        "<msg2@example.com>",
    )

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="primary@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="<p>Thanks for the update.</p>",
        body_format="html",
        thread_id="thread123",
        include_signature=True,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    message_body = create_kwargs["body"]["message"]
    parsed = _parse_raw_message(message_body["raw"])
    raw_text = base64.urlsafe_b64decode(message_body["raw"]).decode(
        "utf-8", errors="ignore"
    )

    assert parsed["From"].addresses[0].addr_spec == "default.alias@example.com"
    assert "Default alias signature" in raw_text
    assert "Primary signature" not in raw_text
    assert parsed["In-Reply-To"] == "<msg2@example.com>"
    assert _unfold(parsed["References"]) == "<msg1@example.com> <msg2@example.com>"
    assert message_body["threadId"] == "thread123"
    list_mock.assert_called_once_with(userId="me")


@pytest.mark.asyncio
async def test_draft_gmail_message_explicit_send_as_overrides_default():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {
        "id": "draft_explicit_alias"
    }
    list_mock = mock_service.users().settings().sendAs().list
    list_mock.return_value.execute.return_value = {
        "sendAs": [
            {
                "sendAsEmail": "default@example.com",
                "signature": "<div>Default signature</div>",
                "isPrimary": True,
                "isDefault": True,
            },
            {
                "sendAsEmail": "alias@example.com",
                "signature": "<div>Explicit alias signature</div>",
                "isPrimary": False,
                "isDefault": False,
            },
        ]
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Explicit alias",
        body="<p>Hello</p>",
        body_format="html",
        include_signature=True,
        from_email="alias@example.com",
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    parsed = _parse_raw_message(raw_message)
    raw_text = base64.urlsafe_b64decode(raw_message).decode("utf-8", errors="ignore")

    assert parsed["From"] == "alias@example.com"
    assert "Explicit alias signature" in raw_text
    assert "Default signature" not in raw_text
    list_mock.assert_called_once_with(userId="me")


@pytest.mark.asyncio
async def test_draft_gmail_message_unlisted_alias_without_signature_gets_no_name():
    """An alias with no Send-As entry never borrows another identity's name."""
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {
        "id": "draft_explicit_alias_no_signature"
    }
    list_mock = mock_service.users().settings().sendAs().list

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Explicit alias without signature",
        body="Hello",
        include_signature=False,
        from_email="alias@example.com",
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    parsed = _parse_raw_message(raw_message)

    assert parsed["From"] == "alias@example.com"
    assert list_mock.call_count == 1


@pytest.mark.asyncio
async def test_draft_gmail_message_falls_back_when_send_as_entries_are_empty():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {
        "id": "draft_empty_send_as"
    }
    mock_service.users().settings().sendAs().list().execute.return_value = {
        "sendAs": []
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Empty send-as settings",
        body="Hello",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    parsed = _parse_raw_message(create_kwargs["body"]["message"]["raw"])

    assert parsed["From"] == "user@example.com"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("send_as_entries", "expected_from"),
    [
        (
            [
                {"sendAsEmail": "first@example.com"},
                {"sendAsEmail": "primary@example.com", "isPrimary": True},
            ],
            "primary@example.com",
        ),
        (
            [
                {"sendAsEmail": "first@example.com"},
                {"sendAsEmail": "second@example.com"},
            ],
            "first@example.com",
        ),
    ],
)
async def test_draft_gmail_message_send_as_fallback_order(
    send_as_entries, expected_from
):
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {
        "id": "draft_send_as_fallback"
    }
    mock_service.users().settings().sendAs().list().execute.return_value = {
        "sendAs": send_as_entries
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Send-as fallback order",
        body="Hello",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    parsed = _parse_raw_message(create_kwargs["body"]["message"]["raw"])

    assert parsed["From"] == expected_from


@pytest.mark.asyncio
async def test_draft_gmail_message_falls_back_when_send_as_access_is_forbidden():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {
        "id": "draft_forbidden_send_as"
    }
    mock_service.users().settings().sendAs().list().execute.side_effect = HttpError(
        resp=SimpleNamespace(status=403, reason="Forbidden"),
        content=b'{"error":{"reason":"insufficientPermissions"}}',
    )

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Unavailable send-as settings",
        body="Hello",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    parsed = _parse_raw_message(create_kwargs["body"]["message"]["raw"])

    assert parsed["From"] == "user@example.com"


@pytest.mark.asyncio
async def test_draft_gmail_message_aborts_on_send_as_rate_limit():
    mock_service = _mock_gmail_service()
    mock_service.users().settings().sendAs().list().execute.side_effect = HttpError(
        resp=SimpleNamespace(status=429, reason="Too Many Requests"),
        content=b'{"error":{"reason":"rateLimitExceeded"}}',
    )

    with pytest.raises(ToolError, match="Failed to fetch Gmail send-as signatures"):
        await _unwrap(draft_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            subject="Rate-limited send-as settings",
            body="Hello",
            include_signature=False,
        )

    mock_service.users.return_value.drafts.return_value.create.assert_not_called()


@pytest.mark.asyncio
async def test_send_gmail_message_appends_gmail_signature_html():
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "msg_sig"}
    mock_service.users().settings().sendAs().list().execute.return_value = {
        "sendAs": [
            {
                "sendAsEmail": "user@example.com",
                "isPrimary": True,
                "signature": "<div>Best,<br>Alice</div>",
            }
        ]
    }

    result = await _unwrap(send_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Signature test",
        body="<p>Hello</p>",
        body_format="html",
        include_signature=True,
    )

    assert "Email sent! Message ID: msg_sig" in result

    send_kwargs = (
        mock_service.users.return_value.messages.return_value.send.call_args.kwargs
    )
    raw_message = send_kwargs["body"]["raw"]
    raw_text = base64.urlsafe_b64decode(raw_message).decode("utf-8", errors="ignore")

    assert "<p>Hello</p>" in raw_text
    assert "Best,<br>Alice" in raw_text


@pytest.mark.asyncio
async def test_send_gmail_message_appends_send_as_alias_signature_html():
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "msg_alias"}
    list_mock = mock_service.users().settings().sendAs().list
    list_mock.return_value.execute.return_value = {
        "sendAs": [
            {
                "sendAsEmail": "user@example.com",
                "isPrimary": True,
                "signature": "<div>Primary,<br>Alice</div>",
            },
            {
                "sendAsEmail": "alias@example.com",
                "isPrimary": False,
                "signature": "<div>Alias,<br>Team</div>",
            },
        ]
    }

    result = await _unwrap(send_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Alias signature test",
        body="<p>Hello</p>",
        body_format="html",
        include_signature=True,
        from_email="alias@example.com",
    )

    assert "Email sent! Message ID: msg_alias" in result
    list_mock.assert_called_once_with(userId="me")

    send_kwargs = (
        mock_service.users.return_value.messages.return_value.send.call_args.kwargs
    )
    raw_message = send_kwargs["body"]["raw"]
    raw_text = base64.urlsafe_b64decode(raw_message).decode("utf-8", errors="ignore")

    assert "<p>Hello</p>" in raw_text
    assert "Alias,<br>Team" in raw_text
    assert "Primary,<br>Alice" not in raw_text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 403])
async def test_send_gmail_message_surfaces_signature_rate_limit_error(status):
    mock_service = _mock_gmail_service()
    http_error = HttpError(
        resp=SimpleNamespace(status=status, reason="Too Many Requests"),
        content=b'{"error":{"reason":"rateLimitExceeded"}}',
    )
    mock_service.users().settings().sendAs().list().execute.side_effect = http_error

    with pytest.raises(ToolError, match="Failed to fetch Gmail send-as signatures"):
        await _unwrap(send_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            subject="Signature test",
            body="<p>Hello</p>",
            body_format="html",
            include_signature=True,
        )

    assert mock_service.users.return_value.messages.return_value.send.call_count == 0


@pytest.mark.asyncio
async def test_send_gmail_message_skips_signature_when_disabled():
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "msg_nosig"}
    list_mock = mock_service.users().settings().sendAs().list

    await _unwrap(send_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="No signature",
        body="<p>Hello</p>",
        body_format="html",
        include_signature=False,
    )

    assert list_mock.call_count == 1

    send_kwargs = (
        mock_service.users.return_value.messages.return_value.send.call_args.kwargs
    )
    raw_message = send_kwargs["body"]["raw"]
    raw_text = base64.urlsafe_b64decode(raw_message).decode("utf-8", errors="ignore")

    assert "<p>Hello</p>" in raw_text
    assert "Best," not in raw_text


@pytest.mark.asyncio
async def test_draft_gmail_message_builds_threaded_html_reply_as_multipart_alternative():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    mock_service.users().threads().get().execute.return_value = _thread_response(
        "<msg1@example.com>",
        "<msg2@example.com>",
    )

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="<p>Thanks for the update.</p>",
        body_format="html",
        thread_id="thread123",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    parsed = _parse_raw_message(raw_message)

    assert parsed["Subject"] == "Re: Meeting tomorrow"
    assert parsed["To"] == "recipient@example.com"
    assert parsed["In-Reply-To"] == "<msg2@example.com>"
    assert _unfold(parsed["References"]) == "<msg1@example.com> <msg2@example.com>"
    assert parsed.get_content_type() == "multipart/alternative"
    assert parsed.get_body(preferencelist=("plain",)).get_content().strip() == (
        "Thanks for the update."
    )
    assert parsed.get_body(preferencelist=("html",)).get_content().strip() == (
        '<div dir="ltr"><p>Thanks for the update.</p></div>'
    )


@pytest.mark.asyncio
async def test_draft_gmail_message_builds_html_attachments_with_mixed_top_level():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {
        "id": "draft_attachments"
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Attachment test",
        body="<p>Please see attached.</p>",
        body_format="html",
        attachments=[
            {
                "filename": "a.pdf",
                "content": "cGRmMQ==",
                "mime_type": "application/pdf",
            },
            {
                "filename": "b.pdf",
                "content": "cGRmMg==",
                "mime_type": "application/pdf",
            },
        ],
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    parsed = _parse_raw_message(raw_message)
    attachments = list(parsed.iter_attachments())

    assert parsed.get_content_type() == "multipart/mixed"
    assert parsed.get_body(preferencelist=("html",)).get_content().strip() == (
        '<div dir="ltr"><p>Please see attached.</p></div>'
    )
    assert parsed.get_body(preferencelist=("plain",)).get_content().strip() == (
        "Please see attached."
    )
    assert [attachment.get_filename() for attachment in attachments] == [
        "a.pdf",
        "b.pdf",
    ]


@pytest.mark.asyncio
async def test_draft_gmail_message_autofills_reply_recipient_from_thread_target():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message(
                "<msg1@example.com>",
                from_value="Alice Example <alice@example.com>",
                reply_to="reply@example.com",
            )
        ]
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        subject="Meeting tomorrow",
        body="Thanks for the update.",
        thread_id="thread123",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    parsed = _parse_raw_message(create_kwargs["body"]["message"]["raw"])

    assert parsed["To"] == "reply@example.com"


@pytest.mark.asyncio
async def test_draft_gmail_message_fetches_thread_once_when_quoting_reply():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message(
                "<msg1@example.com>",
                from_value="Alice Example <alice@example.com>",
                text="Original plain text",
                html="<p>Original html</p>",
            )
        ]
    }
    mock_service.users.return_value.threads.return_value.get.reset_mock()

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="<p>Thanks for the update.</p>",
        body_format="html",
        thread_id="thread123",
        quote_original=True,
        include_signature=False,
    )

    assert mock_service.users.return_value.threads.return_value.get.call_count == 1
    thread_get_kwargs = (
        mock_service.users.return_value.threads.return_value.get.call_args.kwargs
    )
    assert thread_get_kwargs["format"] == "full"


@pytest.mark.asyncio
async def test_draft_gmail_message_quotes_html_reply_with_signature():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    mock_service.users().settings().sendAs().list().execute.return_value = {
        "sendAs": [
            {
                "sendAsEmail": "user@example.com",
                "isPrimary": True,
                "signature": "<div>Best,<br>Alice</div>",
            }
        ]
    }
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message(
                "<msg1@example.com>",
                from_value="Alice Example <alice@example.com>",
                html="<p>Original html</p>",
            )
        ]
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="<p>Thanks for the update.</p>",
        body_format="html",
        thread_id="thread123",
        quote_original=True,
        include_signature=True,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    html_body = (
        _parse_raw_message(create_kwargs["body"]["message"]["raw"])
        .get_body(preferencelist=("html",))
        .get_content()
    )

    assert 'data-smartmail="gmail_signature"' in html_body
    assert 'class="gmail_quote' in html_body


@pytest.mark.asyncio
async def test_draft_gmail_message_html_newlines_convert_body_not_quoted_original():
    original_html = "<div>\n<span>Hello</span>\n<span>world</span>\n</div>"
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    mock_service.users().threads().get().execute.return_value = {
        "messages": [_thread_message("<msg1@example.com>", html=original_html)]
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="Thanks,\n\nsee you there",
        body_format="html",
        thread_id="thread123",
        quote_original=True,
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    parsed = _parse_raw_message(create_kwargs["body"]["message"]["raw"])
    # SMTP policy emits CRLF; compare against the LF the caller passed.
    html_body = (
        parsed.get_body(preferencelist=("html",)).get_content().replace("\r\n", "\n")
    )

    assert "Thanks,<br><br>\nsee you there" in html_body.split("gmail_quote")[0]
    assert original_html in html_body


@pytest.mark.asyncio
async def test_draft_gmail_message_autofills_reply_headers_from_thread():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    mock_service.users().threads().get().execute.return_value = _thread_response(
        "<msg1@example.com>",
        "<msg2@example.com>",
        "<msg3@example.com>",
    )

    result = await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="Thanks for the update.",
        thread_id="thread123",
        include_signature=False,
    )

    # Verify threads().get() was called with correct parameters
    thread_get_kwargs = (
        mock_service.users.return_value.threads.return_value.get.call_args.kwargs
    )
    assert thread_get_kwargs["userId"] == "me"
    assert thread_get_kwargs["id"] == "thread123"
    assert thread_get_kwargs["format"] == "full"
    assert thread_get_kwargs["fields"] == (
        "messages(labelIds,payload(headers,mimeType,parts(mimeType,parts(mimeType,parts))))"
    )

    assert "Draft created! Draft ID: draft_reply" in result

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    raw_text = base64.urlsafe_b64decode(raw_message).decode("utf-8", errors="ignore")

    assert "In-Reply-To: <msg3@example.com>" in raw_text
    assert (
        "References: <msg1@example.com> <msg2@example.com> <msg3@example.com>"
        in _unfold(raw_text)
    )
    assert create_kwargs["body"]["message"]["threadId"] == "thread123"


@pytest.mark.asyncio
async def test_draft_gmail_message_skips_existing_draft_as_default_reply_parent():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    thread_messages = [
        _thread_message("<latest-sent@example.com>"),
        _thread_message("<existing-draft@example.com>"),
    ]
    thread_messages[-1]["labelIds"] = ["DRAFT"]
    mock_service.users().threads().get().execute.return_value = {
        "messages": thread_messages
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="Thanks for the update.",
        thread_id="thread123",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    message_body = create_kwargs["body"]["message"]
    parsed = _parse_raw_message(message_body["raw"])

    assert parsed["In-Reply-To"] == "<latest-sent@example.com>"
    assert _unfold(parsed["References"]) == "<latest-sent@example.com>"
    assert message_body["threadId"] == "thread123"


@pytest.mark.asyncio
async def test_draft_gmail_message_skips_headerless_default_reply_parent():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    headerless_latest = _thread_message(
        "<remove-me@example.com>",
        from_value="Carol Example <carol@example.com>",
    )
    headerless_latest["payload"]["headers"] = [
        header
        for header in headerless_latest["payload"]["headers"]
        if header["name"] != "Message-ID"
    ]
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message(
                "<latest-replyable@example.com>",
                from_value="Alice Example <alice@example.com>",
                reply_to="alice-replies@example.com",
            ),
            headerless_latest,
        ]
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        subject="Meeting tomorrow",
        body="Thanks for the update.",
        thread_id="thread123",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    parsed = _parse_raw_message(create_kwargs["body"]["message"]["raw"])

    assert parsed["To"] == "alice-replies@example.com"
    assert parsed["In-Reply-To"] == "<latest-replyable@example.com>"
    assert _unfold(parsed["References"]) == "<latest-replyable@example.com>"


@pytest.mark.parametrize(
    ("middle_labels", "latest_in_reply_to", "latest_references", "expected"),
    [
        (
            [],
            "<root@example.com>",
            "<root@example.com>",
            "<root@example.com> <latest@example.com>",
        ),
        (
            ["TRASH"],
            "<middle@example.com>",
            "<root@example.com> <middle@example.com>",
            "<root@example.com> <middle@example.com> <latest@example.com>",
        ),
    ],
)
@pytest.mark.asyncio
async def test_draft_gmail_message_uses_selected_parent_rfc_ancestry(
    middle_labels, latest_in_reply_to, latest_references, expected
):
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    middle = _thread_message(
        "<middle@example.com>",
        in_reply_to="<root@example.com>",
        references="<root@example.com>",
    )
    middle["labelIds"] = middle_labels
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message("<root@example.com>"),
            middle,
            _thread_message(
                "<latest@example.com>",
                in_reply_to=latest_in_reply_to,
                references=latest_references,
            ),
        ]
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="Thanks for the update.",
        thread_id="thread123",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    parsed = _parse_raw_message(create_kwargs["body"]["message"]["raw"])

    assert parsed["In-Reply-To"] == "<latest@example.com>"
    assert _unfold(parsed["References"]) == expected


@pytest.mark.parametrize("reaction_depth", [0, 1, 2, 3, 5])
@pytest.mark.asyncio
async def test_draft_gmail_message_skips_emoji_reaction_as_reply_parent(reaction_depth):
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    reaction = _thread_message(
        "<reaction@example.com>",
        in_reply_to="<latest@example.com>",
        references="<root@example.com> <latest@example.com>",
    )
    reaction_part = {"mimeType": "text/vnd.google.email-reaction+json"}
    for _ in range(reaction_depth):
        reaction_part = {
            "mimeType": "multipart/mixed",
            "parts": [{"mimeType": "text/plain"}, reaction_part],
        }
    reaction["payload"].update(reaction_part)
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message("<root@example.com>"),
            _thread_message(
                "<latest@example.com>",
                in_reply_to="<root@example.com>",
                references="<root@example.com>",
            ),
            reaction,
        ]
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="Thanks for the update.",
        thread_id="thread123",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    parsed = _parse_raw_message(create_kwargs["body"]["message"]["raw"])

    assert parsed["In-Reply-To"] == "<latest@example.com>"
    assert _unfold(parsed["References"]) == "<root@example.com> <latest@example.com>"


@pytest.mark.asyncio
async def test_draft_gmail_message_uses_explicit_in_reply_to_when_filling_references():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    mock_service.users().threads().get().execute.return_value = _thread_response(
        "<msg1@example.com>",
        "<msg2@example.com>",
        "<msg3@example.com>",
    )

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="Replying to an earlier message.",
        thread_id="thread123",
        in_reply_to="<msg2@example.com>",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    raw_text = base64.urlsafe_b64decode(raw_message).decode("utf-8", errors="ignore")

    assert "In-Reply-To: <msg2@example.com>" in raw_text
    assert "References: <msg1@example.com> <msg2@example.com>" in _unfold(raw_text)
    assert "<msg3@example.com>" not in raw_text


@pytest.mark.asyncio
async def test_draft_gmail_message_uses_explicit_trashed_reply_target_context():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    trashed_target = _thread_message(
        "<trashed-target@example.com>",
        from_value="Bob Example <bob@example.com>",
        reply_to="bob-replies@example.com",
        in_reply_to="<root@example.com>",
        references="<root@example.com>",
    )
    trashed_target["labelIds"] = ["TRASH"]
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message("<root@example.com>"),
            trashed_target,
            _thread_message(
                "<latest@example.com>",
                from_value="Carol Example <carol@example.com>",
                in_reply_to="<root@example.com>",
                references="<root@example.com>",
            ),
        ]
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        subject="Meeting tomorrow",
        body="Replying to the selected older message.",
        thread_id="thread123",
        in_reply_to="<trashed-target@example.com>",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    parsed = _parse_raw_message(create_kwargs["body"]["message"]["raw"])

    assert parsed["To"] == "bob-replies@example.com"
    assert parsed["In-Reply-To"] == "<trashed-target@example.com>"
    assert _unfold(parsed["References"]) == (
        "<root@example.com> <trashed-target@example.com>"
    )


@pytest.mark.asyncio
async def test_draft_gmail_message_defaults_to_latest_when_only_references_are_given():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    mock_service.users().threads().get().execute.return_value = _thread_response(
        "<msg1@example.com>",
        "<msg2@example.com>",
        "<msg3@example.com>",
    )

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="Replying to an earlier message.",
        thread_id="thread123",
        references="<msg1@example.com> <msg2@example.com>",
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    raw_text = base64.urlsafe_b64decode(raw_message).decode("utf-8", errors="ignore")

    assert "In-Reply-To: <msg3@example.com>" in raw_text
    assert (
        "References: <msg1@example.com> <msg2@example.com> <msg3@example.com>"
        in _unfold(raw_text)
    )


@pytest.mark.asyncio
async def test_draft_gmail_message_gracefully_degrades_when_thread_fetch_fails():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    mock_service.users().threads().get().execute.side_effect = RuntimeError("boom")

    result = await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="Thanks for the update.",
        thread_id="thread123",
        include_signature=False,
    )

    assert "Draft created! Draft ID: draft_reply" in result

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    raw_text = base64.urlsafe_b64decode(raw_message).decode("utf-8", errors="ignore")

    assert "In-Reply-To:" not in raw_text
    assert "References:" not in raw_text
    assert "threadId" not in create_kwargs["body"]["message"]


@pytest.mark.asyncio
async def test_draft_gmail_message_gracefully_degrades_when_thread_has_no_messages():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    mock_service.users().threads().get().execute.return_value = {"messages": []}

    result = await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Meeting tomorrow",
        body="Thanks for the update.",
        thread_id="thread123",
        include_signature=False,
    )

    assert "Draft created! Draft ID: draft_reply" in result

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_message = create_kwargs["body"]["message"]["raw"]
    raw_text = base64.urlsafe_b64decode(raw_message).decode("utf-8", errors="ignore")

    assert "In-Reply-To:" not in raw_text
    assert "References:" not in raw_text
    assert "threadId" not in create_kwargs["body"]["message"]


@pytest.mark.asyncio
async def test_draft_gmail_message_refuses_reply_when_all_messages_trashed():
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    trashed_messages = [
        _thread_message("<msg1@example.com>"),
        _thread_message("<msg2@example.com>"),
    ]
    for message in trashed_messages:
        message["labelIds"] = ["TRASH"]
    mock_service.users().threads().get().execute.return_value = {
        "messages": trashed_messages
    }

    with pytest.raises(UserInputError, match="no message outside Trash and Spam"):
        await _unwrap(draft_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            subject="Meeting tomorrow",
            body="Thanks for the update.",
            thread_id="thread123",
            include_signature=False,
        )

    create = mock_service.users.return_value.drafts.return_value.create
    create.return_value.execute.assert_not_called()


# ---------------------------------------------------------------------------
# URL-based attachment tests
# ---------------------------------------------------------------------------


def test_try_read_local_attachment_reads_from_storage(tmp_path, monkeypatch):
    """MCP attachment URLs should be resolved from local storage."""
    import core.attachment_storage as storage_mod

    monkeypatch.setattr(storage_mod, "STORAGE_DIR", tmp_path)

    # Write a fake attachment file matching the naming convention.
    file_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    (tmp_path / f"report_{file_id[:8]}.pdf").write_bytes(b"%PDF-fake")

    storage = storage_mod.AttachmentStorage()
    monkeypatch.setattr(storage_mod, "_attachment_storage", storage)

    # Manually register metadata so get_attachment_path works.
    from datetime import datetime, timedelta

    storage._metadata[file_id] = {
        "file_path": str(tmp_path / f"report_{file_id[:8]}.pdf"),
        "filename": "report.pdf",
        "mime_type": "application/pdf",
        "size": 9,
        "created_at": datetime.now(),
        "expires_at": datetime.now() + timedelta(hours=1),
    }

    result = _try_read_local_attachment(f"/attachments/{file_id}")
    assert result is not None
    data, filename, mime_type = result
    assert data == b"%PDF-fake"
    assert filename == "report.pdf"
    assert mime_type == "application/pdf"


def test_try_read_local_attachment_returns_none_for_non_attachment_url():
    """Non-attachment URLs should return None (fall through to HTTP fetch)."""
    assert _try_read_local_attachment("https://example.com/file.pdf") is None


def test_try_read_local_attachment_rejects_untrusted_origin(tmp_path, monkeypatch):
    file_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    file_path = tmp_path / "report.pdf"
    file_path.write_bytes(b"%PDF-fake")

    storage = gmail_tools.get_attachment_storage()
    monkeypatch.setattr(
        storage,
        "get_attachment_metadata",
        lambda requested_file_id: (
            {
                "filename": "report.pdf",
                "mime_type": "application/pdf",
            }
            if requested_file_id == file_id
            else None
        ),
    )
    monkeypatch.setattr(
        storage,
        "get_attachment_path",
        lambda requested_file_id: file_path if requested_file_id == file_id else None,
    )
    monkeypatch.delenv("WORKSPACE_EXTERNAL_URL", raising=False)

    result = _try_read_local_attachment(f"https://evil.example/attachments/{file_id}")
    assert result is None


def test_try_read_local_attachment_requires_metadata_without_scan_fallback(
    tmp_path, monkeypatch
):
    file_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    (tmp_path / f"report_{file_id[:8]}.pdf").write_bytes(b"%PDF-fake")

    storage = gmail_tools.get_attachment_storage()
    monkeypatch.setattr(storage, "get_attachment_metadata", lambda _file_id: None)
    monkeypatch.setattr(storage, "get_attachment_path", lambda _file_id: None)

    result = _try_read_local_attachment(f"/attachments/{file_id}")
    assert result is None


def test_try_read_local_attachment_checks_file_size_before_reading(
    tmp_path, monkeypatch
):
    file_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    file_path = tmp_path / "large.bin"
    file_path.write_bytes(b"0123456789")

    storage = gmail_tools.get_attachment_storage()
    monkeypatch.setattr(
        storage,
        "get_attachment_metadata",
        lambda requested_file_id: (
            {
                "filename": "large.bin",
                "mime_type": "application/octet-stream",
            }
            if requested_file_id == file_id
            else None
        ),
    )
    monkeypatch.setattr(
        storage,
        "get_attachment_path",
        lambda requested_file_id: file_path if requested_file_id == file_id else None,
    )
    monkeypatch.setattr(gmail_tools, "MAX_EMAIL_ATTACHMENT_BYTES", 5)

    with pytest.raises(ValueError, match="Attachment exceeds 5 bytes"):
        _try_read_local_attachment(f"/attachments/{file_id}")


@pytest.mark.asyncio
async def test_resolve_url_attachments_fetches_external_url(monkeypatch):
    """External URLs should be fetched via streamed SSRF-safe download."""
    fake_response = _FakeStreamResponse(
        200,
        headers={"content-type": "application/pdf"},
        chunks=[b"file-", b"bytes"],
    )

    monkeypatch.setattr(
        gmail_tools, "ssrf_safe_stream", _mock_stream_response(fake_response)
    )

    attachments = [{"url": "https://example.com/report.pdf"}]
    resolved = await _resolve_url_attachments(attachments)

    assert len(resolved) == 1
    assert resolved[0]["_resolved_bytes"] == b"file-bytes"
    assert resolved[0]["filename"] == "report.pdf"
    assert resolved[0]["mime_type"] == "application/pdf"


@pytest.mark.asyncio
async def test_resolve_url_attachments_preserves_non_url_entries():
    """Entries with path or content should pass through unchanged."""
    attachments = [
        {"path": "/some/file.txt"},
        {"content": "aGVsbG8=", "filename": "hello.txt"},
    ]
    resolved = await _resolve_url_attachments(attachments)
    assert resolved == attachments


@pytest.mark.asyncio
async def test_resolve_url_attachments_uses_provided_filename(monkeypatch):
    """User-specified filename should take precedence over URL-derived name."""
    fake_response = _FakeStreamResponse(
        200,
        headers={"content-type": "text/plain"},
        chunks=[b"data"],
    )

    monkeypatch.setattr(
        gmail_tools, "ssrf_safe_stream", _mock_stream_response(fake_response)
    )

    attachments = [{"url": "https://example.com/abc123", "filename": "my_report.txt"}]
    resolved = await _resolve_url_attachments(attachments)
    assert resolved[0]["filename"] == "my_report.txt"


@pytest.mark.asyncio
async def test_resolve_url_attachments_rejects_oversized(monkeypatch):
    """Attachments exceeding 25 MB should be skipped (passed through for error)."""
    big_data = b"x" * (26 * 1024 * 1024)
    fake_response = _FakeStreamResponse(
        200,
        headers={"content-type": "application/octet-stream"},
        chunks=[big_data],
    )

    monkeypatch.setattr(
        gmail_tools, "ssrf_safe_stream", _mock_stream_response(fake_response)
    )

    attachments = [{"url": "https://example.com/huge.bin"}]
    resolved = await _resolve_url_attachments(attachments)
    # Should pass through the original dict (no _resolved_bytes).
    assert "_resolved_bytes" not in resolved[0]
    assert resolved[0]["url"] == "https://example.com/huge.bin"


@pytest.mark.asyncio
async def test_draft_gmail_message_with_url_attachment(monkeypatch):
    """End-to-end: draft_gmail_message should accept a URL attachment."""
    fake_response = _FakeStreamResponse(
        200,
        headers={"content-type": "application/pdf"},
        chunks=[b"pdf-content-here"],
    )

    monkeypatch.setattr(
        gmail_tools, "ssrf_safe_stream", _mock_stream_response(fake_response)
    )

    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_url"}

    result = await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="URL attachment test",
        body="See attached from URL.",
        attachments=[{"url": "https://example.com/doc.pdf", "filename": "doc.pdf"}],
        include_signature=False,
    )

    assert "Draft created with 1 attachment(s)! Draft ID: draft_url" in result

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    raw_bytes = base64.urlsafe_b64decode(create_kwargs["body"]["message"]["raw"])
    assert b"Content-Disposition: attachment;" in raw_bytes
    assert b"doc.pdf" in raw_bytes


@pytest.mark.asyncio
async def test_send_gmail_message_with_url_attachment(monkeypatch):
    """End-to-end: send_gmail_message should accept a URL attachment."""
    fake_response = _FakeStreamResponse(
        200,
        headers={"content-type": "application/pdf"},
        chunks=[b"pdf-content-here"],
    )

    monkeypatch.setattr(
        gmail_tools, "ssrf_safe_stream", _mock_stream_response(fake_response)
    )

    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "msg_url"}

    result = await _unwrap(send_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="URL attachment test",
        body="See attached from URL.",
        attachments=[{"url": "https://example.com/doc.pdf", "filename": "doc.pdf"}],
        include_signature=False,
    )

    assert "Email sent with 1 attachment(s)! Message ID: msg_url" in result

    create_kwargs = (
        mock_service.users.return_value.messages.return_value.send.call_args.kwargs
    )
    raw_bytes = base64.urlsafe_b64decode(create_kwargs["body"]["raw"])
    assert b"Content-Disposition: attachment;" in raw_bytes
    assert b"doc.pdf" in raw_bytes


@pytest.mark.asyncio
async def test_send_gmail_message_autofills_reply_headers_from_thread():
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "sent_reply"}
    mock_service.users().threads().get().execute.return_value = _thread_response(
        "<msg1@example.com>",
        "<msg2@example.com>",
    )

    await _unwrap(send_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Re: Meeting tomorrow",
        body="Thanks for the update.",
        thread_id="thread123",
        include_signature=False,
    )

    send_kwargs = (
        mock_service.users.return_value.messages.return_value.send.call_args.kwargs
    )
    parsed = _parse_raw_message(send_kwargs["body"]["raw"])
    assert parsed["In-Reply-To"] == "<msg2@example.com>"
    assert _unfold(parsed["References"]) == "<msg1@example.com> <msg2@example.com>"


@pytest.mark.asyncio
async def test_send_gmail_message_preserves_caller_reply_headers():
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "sent_reply"}
    mock_service.users().threads().get().execute.return_value = _thread_response(
        "<msg1@example.com>",
        "<msg2@example.com>",
    )

    await _unwrap(send_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Re: Meeting tomorrow",
        body="Thanks.",
        thread_id="thread123",
        in_reply_to="<msg1@example.com>",
        references="<msg1@example.com>",
        include_signature=False,
    )

    send_kwargs = (
        mock_service.users.return_value.messages.return_value.send.call_args.kwargs
    )
    parsed = _parse_raw_message(send_kwargs["body"]["raw"])
    assert parsed["In-Reply-To"] == "<msg1@example.com>"
    assert _unfold(parsed["References"]) == "<msg1@example.com>"


@pytest.mark.asyncio
async def test_send_gmail_message_quotes_original_when_requested():
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "sent_reply"}
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message(
                "<msg1@example.com>",
                from_value="Alice Example <alice@example.com>",
                text="Original plain text",
            )
        ]
    }

    await _unwrap(send_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Re: Meeting tomorrow",
        body="Thanks for the update.",
        thread_id="thread123",
        quote_original=True,
        include_signature=False,
    )

    send_kwargs = (
        mock_service.users.return_value.messages.return_value.send.call_args.kwargs
    )
    parsed = _parse_raw_message(send_kwargs["body"]["raw"])
    payload = parsed.get_body(preferencelist=("plain",)).get_content()
    assert "Alice Example <alice@example.com> wrote:" in payload
    assert "> Original plain text" in payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cc, expected_cc",
    [
        (None, "bob@example.com, carol@example.com"),
        ("", None),
        ("explicit@example.com", "explicit@example.com"),
    ],
)
async def test_send_gmail_message_reply_all_derives_recipients(cc, expected_cc):
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "sent_reply"}
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message(
                "<msg1@example.com>",
                from_value="Alice Example <alice@example.com>",
                to_value="user@example.com, bob@example.com",
                cc_value="carol@example.com",
            )
        ]
    }

    await _unwrap(send_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        subject="Re: Meeting tomorrow",
        body="Thanks all.",
        thread_id="thread123",
        reply_all=True,
        cc=cc,
        include_signature=False,
    )

    send_kwargs = (
        mock_service.users.return_value.messages.return_value.send.call_args.kwargs
    )
    parsed = _parse_raw_message(send_kwargs["body"]["raw"])
    assert parsed["To"] == "alice@example.com"
    assert parsed["Cc"] == expected_cc


@pytest.mark.asyncio
async def test_send_gmail_message_reply_all_prefers_reply_to_and_explicit_cc():
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "sent_reply"}
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message(
                "<msg1@example.com>",
                from_value="noreply@example.com",
                reply_to="alice@example.com",
                to_value="user@example.com, bob@example.com",
            )
        ]
    }

    await _unwrap(send_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        subject="Re: Meeting tomorrow",
        body="Thanks.",
        thread_id="thread123",
        reply_all=True,
        cc="explicit@example.com",
        include_signature=False,
    )

    send_kwargs = (
        mock_service.users.return_value.messages.return_value.send.call_args.kwargs
    )
    parsed = _parse_raw_message(send_kwargs["body"]["raw"])
    assert parsed["To"] == "alice@example.com"
    assert parsed["Cc"] == "explicit@example.com"


@pytest.mark.asyncio
async def test_send_gmail_message_reply_all_moves_sender_to_cc_when_to_is_explicit():
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "sent_reply"}
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message(
                "<msg1@example.com>",
                from_value="Alice Example <alice@example.com>",
                to_value="user@example.com, bob@example.com",
                cc_value="carol@example.com",
            )
        ]
    }

    await _unwrap(send_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="dave@example.com",
        subject="Re: Meeting tomorrow",
        body="Looping in Dave.",
        thread_id="thread123",
        reply_all=True,
        include_signature=False,
    )

    send_kwargs = (
        mock_service.users.return_value.messages.return_value.send.call_args.kwargs
    )
    parsed = _parse_raw_message(send_kwargs["body"]["raw"])
    assert parsed["To"] == "dave@example.com"
    # Redirecting To must not drop Alice from the reply-all entirely.
    assert parsed["Cc"] == "alice@example.com, bob@example.com, carol@example.com"


@pytest.mark.asyncio
async def test_send_gmail_message_reply_all_never_addresses_the_account_itself():
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "sent_reply"}
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message(
                "<msg1@example.com>",
                from_value="user@example.com",
                to_value="alice@example.com",
                cc_value="bob@example.com",
            )
        ]
    }

    mock_service.users.return_value.messages.return_value.send.reset_mock()

    # The message being replied to was sent by the account, so there is no
    # sender to reply to; deriving one would address the account itself.
    with pytest.raises(UserInputError, match="Could not derive a recipient"):
        await _unwrap(send_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            subject="Re: Meeting tomorrow",
            body="One more thing.",
            thread_id="thread123",
            reply_all=True,
            include_signature=False,
        )

    mock_service.users.return_value.messages.return_value.send.assert_not_called()


@pytest.mark.asyncio
async def test_send_gmail_message_reply_all_excludes_the_send_as_alias_from_to():
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "sent_reply"}
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message(
                "<msg1@example.com>",
                from_value="Alias <alias@example.com>",
                to_value="alice@example.com",
                cc_value="bob@example.com",
            )
        ]
    }

    mock_service.users.return_value.messages.return_value.send.reset_mock()

    with pytest.raises(UserInputError, match="Could not derive a recipient"):
        await _unwrap(send_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            from_email="alias@example.com",
            subject="Re: Meeting tomorrow",
            body="One more thing.",
            thread_id="thread123",
            reply_all=True,
            include_signature=False,
        )

    mock_service.users.return_value.messages.return_value.send.assert_not_called()


@pytest.mark.asyncio
async def test_send_gmail_message_reply_all_stops_without_reply_context():
    mock_service = _mock_gmail_service()
    mock_service.users().threads().get().execute.return_value = {"messages": []}

    # An explicit 'to' must not let the send go through with only the caller's
    # recipients, silently dropping everyone reply-all would add.
    with pytest.raises(UserInputError, match="reply-all recipients cannot be derived"):
        await _unwrap(send_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="alice@example.com",
            subject="Re: Meeting tomorrow",
            body="Thanks all.",
            thread_id="thread123",
            reply_all=True,
        )

    mock_service.users.return_value.messages.return_value.send.assert_not_called()


@pytest.mark.asyncio
async def test_send_gmail_message_reply_all_requires_a_thread_id():
    mock_service = _mock_gmail_service()

    with pytest.raises(UserInputError, match="'reply_all' requires a thread_id"):
        await _unwrap(send_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            subject="Hello",
            body="Hi there!",
            reply_all=True,
            include_signature=False,
        )

    mock_service.users.return_value.messages.return_value.send.assert_not_called()
    # Validation runs before the thread fetch, so no API call is made at all.
    mock_service.users.return_value.threads.return_value.get.assert_not_called()


@pytest.mark.asyncio
async def test_send_gmail_message_requires_to_without_reply_all():
    mock_service = _mock_gmail_service()

    with pytest.raises(UserInputError, match="'to' is required"):
        await _unwrap(send_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            subject="Hello",
            body="Hi there!",
        )


@pytest.mark.asyncio
async def test_send_gmail_message_requires_to_when_forwarding():
    mock_service = _mock_gmail_service()

    # 'to' is optional on the signature only so reply_all can derive it; a
    # forward has no thread to derive from and must still be rejected here
    # rather than by Gmail's API.
    with pytest.raises(UserInputError, match="'to' is required when forwarding"):
        await _unwrap(send_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            body="FYI - see below.",
            forward_message_id="abc123",
        )

    mock_service.users.return_value.messages.return_value.get.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cc, expected_cc",
    [
        (None, "bob@example.com, carol@example.com"),
        ("", None),
        ("explicit@example.com", "explicit@example.com"),
    ],
)
async def test_draft_gmail_message_reply_all_derives_recipients(cc, expected_cc):
    mock_service = _mock_gmail_service()
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    mock_service.users().threads().get().execute.return_value = {
        "messages": [
            _thread_message(
                "<msg1@example.com>",
                from_value="Alice Example <alice@example.com>",
                to_value="user@example.com, bob@example.com",
                cc_value="carol@example.com",
            )
        ]
    }

    await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        subject="Re: Meeting tomorrow",
        body="Thanks all.",
        thread_id="thread123",
        reply_all=True,
        cc=cc,
        include_signature=False,
    )

    create_kwargs = (
        mock_service.users.return_value.drafts.return_value.create.call_args.kwargs
    )
    parsed = _parse_raw_message(create_kwargs["body"]["message"]["raw"])
    assert parsed["To"] == "alice@example.com"
    assert parsed["Cc"] == expected_cc


@pytest.mark.asyncio
async def test_draft_gmail_message_reply_all_stops_without_reply_context():
    mock_service = _mock_gmail_service()
    mock_service.users().threads().get().execute.return_value = {"messages": []}

    # An explicit subject must not let the draft fall through with only the
    # caller's recipients, silently dropping everyone reply-all would add.
    with pytest.raises(UserInputError, match="reply-all recipients cannot be derived"):
        await _unwrap(draft_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="alice@example.com",
            subject="Re: Meeting tomorrow",
            body="Thanks all.",
            thread_id="thread123",
            reply_all=True,
            include_signature=False,
        )

    mock_service.users.return_value.drafts.return_value.create.assert_not_called()


@pytest.mark.asyncio
async def test_draft_gmail_message_reply_all_requires_a_thread_id():
    mock_service = _mock_gmail_service()

    with pytest.raises(UserInputError, match="'reply_all' requires a thread_id"):
        await _unwrap(draft_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            subject="Hello",
            body="Hi there!",
            reply_all=True,
            include_signature=False,
        )

    mock_service.users.return_value.drafts.return_value.create.assert_not_called()
    mock_service.users.return_value.threads.return_value.get.assert_not_called()


@pytest.mark.asyncio
async def test_draft_gmail_message_forward_creates_draft_instead_of_sending():
    mock_service = _mock_gmail_service()
    mock_service.users().messages().get().execute.return_value = {
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "Subject", "value": "Quarterly"},
                {"name": "From", "value": "alice@example.com"},
            ],
            "body": {"data": base64.urlsafe_b64encode(b"Numbers inside.").decode()},
        }
    }
    mock_service.users().drafts().create().execute.return_value = {"id": "draft123"}

    result = await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        body="FYI - see below.",
        forward_message_id="abc123",
    )

    assert result == "Forward draft created! Draft ID: draft123"
    mock_service.users().messages().send().execute.assert_not_called()
    raw = (
        mock_service.users().drafts().create.call_args.kwargs["body"]["message"]["raw"]
    )
    drafted = BytesParser(policy=policy.default).parsebytes(
        base64.urlsafe_b64decode(raw)
    )
    assert drafted["Subject"] == "Fwd: Quarterly"
    assert drafted["To"] == "recipient@example.com"
    assert "FYI - see below." in drafted.get_body().get_content()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("from_email", "expected_from"),
    [
        (None, "Example User <default.alias@example.com>"),
        ("primary@example.com", "Example User <primary@example.com>"),
    ],
)
async def test_forward_draft_selects_send_as_identity(from_email, expected_from):
    service = _mock_gmail_service()
    service.users().settings().sendAs().list().execute.return_value = (
        _default_alias_send_as_response()
    )
    service.users().messages().get().execute.return_value = _thread_message(
        "original", text="Original body"
    )
    service.users().settings().sendAs().list.reset_mock()

    await _unwrap(draft_gmail_message)(
        service=service,
        user_google_email="primary@example.com",
        forward_message_id="original",
        from_email=from_email,
        include_signature=False,
    )

    raw = service.users().drafts().create.call_args.kwargs["body"]["message"]["raw"]
    drafted = _parse_raw_message(raw)
    assert drafted["From"] == expected_from
    assert "signature" not in drafted.get_body().get_content()
    service.users().settings().sendAs().list.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [draft_gmail_message, send_gmail_message])
@pytest.mark.parametrize(
    ("from_name", "expected_from"),
    [
        (None, "Example User <user@example.com>"),
        ("Custom Name", "Custom Name <user@example.com>"),
    ],
)
async def test_forward_uses_send_as_display_name(tool, from_name, expected_from):
    """Forwards get the same Send-As displayName fallback as regular sends and
    drafts; an explicit from_name still wins."""
    service = _mock_gmail_service()
    service.users().messages().get().execute.return_value = _thread_message(
        "original", text="Original body"
    )

    await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        forward_message_id="original",
        from_name=from_name,
    )

    if tool is draft_gmail_message:
        raw = service.users().drafts().create.call_args.kwargs["body"]["message"]["raw"]
    else:
        raw = service.users().messages().send.call_args.kwargs["body"]["raw"]
    assert str(_parse_raw_message(raw)["From"]) == expected_from


@pytest.mark.asyncio
async def test_send_forward_without_signature_keeps_send_as_name():
    """With signatures disabled the send-forward path still reads the Send-As
    display name, matching the regular send path."""
    service = _mock_gmail_service()
    service.users().messages().get().execute.return_value = _thread_message(
        "original", text="Original body"
    )
    service.users().settings().sendAs().list.reset_mock()

    await _unwrap(send_gmail_message)(
        service=service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        forward_message_id="original",
        include_signature=False,
    )

    raw = service.users().messages().send.call_args.kwargs["body"]["raw"]
    assert str(_parse_raw_message(raw)["From"]) == "Example User <user@example.com>"
    service.users().settings().sendAs().list.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [draft_gmail_message, send_gmail_message])
@pytest.mark.parametrize("include_original", [True, False])
async def test_forward_includes_caller_attachments(tool, include_original, monkeypatch):
    service = _mock_gmail_service()
    original = _thread_message("original", text="Original body")
    original["payload"]["parts"].append(
        {
            "filename": "original.txt",
            "mimeType": "text/plain",
            "body": {"attachmentId": "att1", "size": 8},
        }
    )
    service.users().messages().get().execute.return_value = original
    service.users().messages().attachments().get().execute.return_value = {
        "data": _encode_part("original")
    }
    service.users().messages().attachments().get.reset_mock()
    monkeypatch.setattr(
        gmail_tools,
        "ssrf_safe_stream",
        _mock_stream_response(_FakeStreamResponse(chunks=[b"downloaded"])),
    )

    result = await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        forward_message_id="original",
        include_forwarded_attachments=include_original,
        attachments=[
            {"url": "https://example.com/extra.txt"},
            {
                "filename": "inline.txt",
                "content": base64.b64encode(b"inline").decode(),
            },
        ],
    )

    if tool is draft_gmail_message:
        raw = service.users().drafts().create.call_args.kwargs["body"]["message"]["raw"]
        service.users().messages().send().execute.assert_not_called()
    else:
        raw = service.users().messages().send.call_args.kwargs["body"]["raw"]
        service.users().drafts().create.assert_not_called()
    files = {
        part.get_filename(): part.get_payload(decode=True)
        for part in _parse_raw_message(raw).iter_attachments()
    }
    expected = {"extra.txt": b"downloaded", "inline.txt": b"inline"}
    if include_original:
        expected["original.txt"] = b"original"
    else:
        service.users().messages().attachments().get.assert_not_called()
    assert files == expected
    assert f"with {len(expected)} attachment(s)" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [draft_gmail_message, send_gmail_message])
@pytest.mark.parametrize("failure", ["url", "content"])
async def test_forward_attachment_failure_prevents_write(tool, failure, monkeypatch):
    service = _mock_gmail_service()
    service.users().messages().get().execute.return_value = _thread_message(
        "original", text="Original body"
    )

    async def fail_download(url):
        raise ValueError("download failed")

    monkeypatch.setattr(gmail_tools, "_download_attachment_bytes", fail_download)
    invalid = (
        {"url": "https://example.com/bad.txt"}
        if failure == "url"
        else {"filename": "bad.txt", "content": "a"}
    )
    with pytest.raises(UserInputError, match="Failed to include requested attachment"):
        await _unwrap(tool)(
            service=service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            forward_message_id="original",
            attachments=[
                {"filename": "good.txt", "content": base64.b64encode(b"good").decode()},
                invalid,
            ],
        )

    service.users().drafts().create.assert_not_called()
    service.users().messages().send.assert_not_called()


@pytest.mark.asyncio
async def test_draft_gmail_message_requires_subject_and_body_unless_forwarding():
    mock_service = _mock_gmail_service()

    with pytest.raises(UserInputError, match="'subject' and 'body' are required"):
        await _unwrap(draft_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            body="Hi there!",
        )

    mock_service.users.return_value.drafts.return_value.create.assert_not_called()


@pytest.mark.asyncio
async def test_send_gmail_message_does_not_fetch_thread_for_a_new_message():
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.return_value = {"id": "sent123"}
    mock_service.users.return_value.threads.return_value.get.reset_mock()

    await _unwrap(send_gmail_message)(
        service=mock_service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        subject="Hello",
        body="Hi there!",
        include_signature=False,
    )

    assert mock_service.users.return_value.threads.return_value.get.call_count == 0
    mock_service.users().messages().send.return_value.execute.assert_called_once_with(
        num_retries=0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        HttpError(resp=SimpleNamespace(status=503, reason="Unavailable"), content=b""),
        ssl.SSLError("record layer failure"),
        ConnectionResetError("reset by peer"),
        TimeoutError("timed out"),
        httplib2.FailedToDecompressContent("bad gzip", {}, b""),
    ],
)
async def test_send_gmail_message_reports_unknown_delivery_on_ambiguous_failure(
    error,
):
    mock_service = _mock_gmail_service()
    mock_service.users().messages().send().execute.side_effect = error

    with pytest.raises(ToolError, match="Check the Sent folder before sending again"):
        await _unwrap(send_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            subject="Hello",
            body="Hi there!",
            include_signature=False,
        )


@pytest.mark.asyncio
async def test_send_gmail_message_passes_through_an_unreached_server():
    mock_service = _mock_gmail_service()
    unreached = httplib2.ServerNotFoundError("Unable to find the server")
    mock_service.users().messages().send().execute.side_effect = unreached

    with pytest.raises(httplib2.ServerNotFoundError):
        await _unwrap(send_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            subject="Hello",
            body="Hi there!",
            include_signature=False,
        )


@pytest.mark.asyncio
async def test_send_gmail_message_passes_through_a_rejected_send():
    mock_service = _mock_gmail_service()
    rejected = HttpError(
        resp=SimpleNamespace(status=400, reason="Invalid To header"), content=b""
    )
    mock_service.users().messages().send().execute.side_effect = rejected

    with pytest.raises(HttpError) as excinfo:
        await _unwrap(send_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            subject="Hello",
            body="Hi there!",
            include_signature=False,
        )

    assert excinfo.value is rejected


def _thread_lookup_error(status, reason):
    return HttpError(
        resp=SimpleNamespace(status=status, reason=reason),
        content=b'{"error":{"message":"' + reason.encode() + b'"}}',
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,reason",
    [
        (400, "Invalid id value"),  # e.g. the FMfcg... token from a Gmail web URL
        (404, "Requested entity was not found."),  # well-formed but unknown
    ],
)
async def test_draft_gmail_message_rejects_an_unresolvable_thread_id(status, reason):
    """A thread_id Gmail rejects must fail loudly, not yield an orphan draft.

    Previously the lookup error was swallowed, no reply headers could be
    derived, threadId was therefore left off the request, and the tool reported
    "Draft created!" for a standalone draft with no recipient and no subject.
    """
    mock_service = _mock_gmail_service()
    mock_service.users().threads().get().execute.side_effect = _thread_lookup_error(
        status, reason
    )
    mock_service.users().drafts().create.reset_mock()

    with pytest.raises(UserInputError, match="not a valid Gmail API") as excinfo:
        await _unwrap(draft_gmail_message)(
            service=mock_service,
            user_google_email="primary@example.com",
            subject="",  # blank -> derive "Re: ..." from the thread, as a reply would
            body="Test 1",
            thread_id="FMfcgzBCDFGHJKLMNPQRSTVWXZbcdfgh",
        )

    # Nothing was written, and the advice names tools that can supply the ID.
    mock_service.users().drafts().create.assert_not_called()
    assert "search_gmail_messages" in str(excinfo.value)


@pytest.mark.asyncio
async def test_draft_gmail_message_keeps_the_soft_fallback_for_transient_errors():
    """A 5xx on the thread lookup is NOT the caller's fault: the existing
    behaviour (warn, fall back to an unthreaded draft) is deliberately kept."""
    mock_service = _mock_gmail_service()
    mock_service.users().threads().get().execute.side_effect = _thread_lookup_error(
        503, "Backend Error"
    )
    mock_service.users().drafts().create().execute.return_value = {"id": "draft_x"}

    result = await _unwrap(draft_gmail_message)(
        service=mock_service,
        user_google_email="primary@example.com",
        to="recipient@example.com",
        subject="Re: hello",
        body="Body",
        thread_id="18c2f3a4b5d6e7f8",
    )

    assert "draft_x" in result


@pytest.mark.asyncio
async def test_send_gmail_message_rejects_an_unresolvable_thread_id():
    """The send path shares the helper, so it gets the same clear error before
    anything is sent."""
    mock_service = _mock_gmail_service()
    mock_service.users().threads().get().execute.side_effect = _thread_lookup_error(
        400, "Invalid id value"
    )
    mock_service.users().messages().send.reset_mock()

    with pytest.raises(UserInputError, match="not a valid Gmail API"):
        await _unwrap(send_gmail_message)(
            service=mock_service,
            user_google_email="user@example.com",
            to="recipient@example.com",
            subject="Re: hello",
            body="Body",
            thread_id="FMfcgzBCDFGHJKLMNPQRSTVWXZbcdfgh",
        )

    mock_service.users().messages().send.assert_not_called()


@pytest.mark.asyncio
async def test_draft_gmail_message_forward_honors_direction(monkeypatch):
    """A draft forward passes an explicit direction through, as send forwards do."""
    captured = {}

    async def fake_forward(**kwargs):
        captured.update(kwargs)
        return "ok"

    monkeypatch.setattr(gmail_tools, "_forward_gmail_message_impl", fake_forward)

    await _unwrap(draft_gmail_message)(
        service=_mock_gmail_service(),
        user_google_email="user@example.com",
        forward_message_id="msg123",
        body="FYI",
        from_email="user@example.com",
        direction="rtl",
        include_signature=False,
    )

    assert captured["direction"] == "rtl"
    assert captured["as_draft"] is True


_ReplyTool = Callable[..., Awaitable[str]]
_ThreadFetch = dict[str, Any] | Exception


def _reply_quote_service(thread: _ThreadFetch) -> Mock:
    """Gmail double for one send or draft, with ``thread`` as the thread fetch."""
    service = _mock_gmail_service()
    service.users().messages().send().execute.return_value = {"id": "sent_reply"}
    service.users().drafts().create().execute.return_value = {"id": "draft_reply"}
    if isinstance(thread, Exception):
        service.users().threads().get().execute.side_effect = thread
    else:
        service.users().threads().get().execute.return_value = thread
    # Count only the calls the tool makes, not the setup above.
    service.users.return_value.threads.return_value.get.reset_mock()
    return service


def _reply_message(service: Mock, tool: _ReplyTool) -> Any:
    """The parsed message ``tool`` sent or drafted."""
    users = service.users.return_value
    if tool is send_gmail_message:
        raw = users.messages.return_value.send.call_args.kwargs["body"]["raw"]
    else:
        raw = users.drafts.return_value.create.call_args.kwargs["body"]["message"][
            "raw"
        ]
    return _parse_raw_message(raw)


def _reply_quote_html(service: Mock, tool: _ReplyTool) -> str:
    """The HTML body of the message ``tool`` sent or drafted."""
    message = _reply_message(service, tool)
    return message.get_body(preferencelist=("html",)).get_content()


_QUOTABLE_THREAD: dict[str, Any] = {
    "messages": [
        _thread_message(
            "<parent@example.com>",
            from_value="Ada Lovelace <ada@example.com>",
            text="Original line",
            html="<div>Original line</div>",
        )
    ]
}

_REPLY_TOOLS = pytest.mark.parametrize(
    "tool", [send_gmail_message, draft_gmail_message], ids=["send", "draft"]
)
_RESULT_ID: dict[_ReplyTool, str] = {
    send_gmail_message: "Message ID: sent_reply",
    draft_gmail_message: "Draft ID: draft_reply",
}


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_reply_quotes_original_when_requested(tool: _ReplyTool) -> None:
    service = _reply_quote_service(_QUOTABLE_THREAD)

    result = await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Meeting tomorrow",
        body="Thanks!",
        thread_id="thread123",
        include_signature=False,
        quote_original=True,
    )

    html_body = _reply_quote_html(service, tool)
    assert "gmail_quote" in html_body
    assert "Ada Lovelace" in html_body
    assert "<div>Original line</div>" in html_body
    assert "not quoted" not in result


@pytest.mark.asyncio
@_REPLY_TOOLS
@pytest.mark.parametrize(
    "quote_kwargs", [{}, {"quote_original": False}], ids=["default", "explicit"]
)
async def test_reply_does_not_quote_unless_requested(
    tool: _ReplyTool, quote_kwargs: dict[str, Any]
) -> None:
    service = _reply_quote_service(_QUOTABLE_THREAD)

    result = await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Meeting tomorrow",
        body="Thanks!",
        thread_id="thread123",
        include_signature=False,
        **quote_kwargs,
    )

    thread_get = service.users.return_value.threads.return_value.get
    assert "fields" in thread_get.call_args.kwargs
    assert "gmail_quote" not in _reply_quote_html(service, tool)
    assert "Original line" not in _reply_quote_html(service, tool)
    assert "not quoted" not in result


@pytest.mark.asyncio
@_REPLY_TOOLS
@pytest.mark.parametrize(
    "quote_kwargs", [{}, {"quote_original": True}], ids=["default", "explicit"]
)
async def test_non_reply_never_quotes(
    tool: _ReplyTool, quote_kwargs: dict[str, Any]
) -> None:
    service = _reply_quote_service(_QUOTABLE_THREAD)

    result = await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Meeting tomorrow",
        body="Hello",
        include_signature=False,
        **quote_kwargs,
    )

    assert service.users.return_value.threads.return_value.get.call_count == 0
    assert "gmail_quote" not in _reply_quote_html(service, tool)
    assert "not quoted" not in result


@pytest.mark.asyncio
@_REPLY_TOOLS
@pytest.mark.parametrize(
    ("thread", "reason"),
    [
        (
            {"messages": [_thread_message("<parent@example.com>", date="not a date")]},
            "it has no parseable From address or Date header",
        ),
        (
            RuntimeError("fetch failed"),
            "the message being replied to could not be loaded from the thread",
        ),
    ],
    ids=["unparseable-date", "fetch-failed"],
)
async def test_reply_reports_dropped_quote(
    tool: _ReplyTool, thread: _ThreadFetch, reason: str
) -> None:
    service = _reply_quote_service(thread)

    result = await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Meeting tomorrow",
        body="Thanks!",
        thread_id="thread123",
        include_signature=False,
        quote_original=True,
    )

    assert "gmail_quote" not in _reply_quote_html(service, tool)
    assert result.endswith(
        f" Note: the original message was not quoted because {reason}."
    )


def _attachment_backed_parent() -> dict[str, Any]:
    """A parent whose text and HTML bodies Gmail stores behind an attachmentId."""
    message = _thread_message(
        "<parent@example.com>", from_value="Ada Lovelace <ada@example.com>"
    )
    message["id"] = "parent123"
    message["payload"]["mimeType"] = "multipart/alternative"
    message["payload"]["parts"] = [
        {"mimeType": mime_type, "body": {"attachmentId": f"att-{n}", "size": 10}}
        for n, mime_type in enumerate(("text/plain", "text/html"))
    ]
    return {"messages": [message]}


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_reply_reports_unfetchable_parent_body(tool: _ReplyTool) -> None:
    service = _reply_quote_service(_attachment_backed_parent())
    service.users().messages().attachments().get().execute.side_effect = ValueError(
        "body fetch failed"
    )

    result = await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Meeting tomorrow",
        body="Thanks!",
        thread_id="thread123",
        include_signature=False,
        quote_original=True,
    )

    assert "gmail_quote" not in _reply_quote_html(service, tool)
    assert "wrote:" not in _reply_quote_html(service, tool)
    assert (
        " Note: the original message was not quoted because its body could not be fetched"
        in result
    )


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_reply_quotes_parent_when_only_one_body_part_is_unfetchable(
    tool: _ReplyTool,
) -> None:
    thread = _attachment_backed_parent()
    thread["messages"][0]["payload"]["parts"][1]["body"] = {
        "data": _encode_part("<div>Original line</div>")
    }
    service = _reply_quote_service(thread)
    service.users().messages().attachments().get().execute.side_effect = ValueError(
        "body fetch failed"
    )

    result = await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Meeting tomorrow",
        body="Thanks!",
        thread_id="thread123",
        include_signature=False,
        quote_original=True,
    )

    assert "<div>Original line</div>" in _reply_quote_html(service, tool)
    assert "not quoted" not in result


@pytest.mark.asyncio
@_REPLY_TOOLS
@pytest.mark.parametrize(
    ("thread", "quoted", "note"),
    [
        (
            {
                "messages": [
                    _thread_message(
                        "<parent@example.com>",
                        from_value="Ada Lovelace <ada@example.com>",
                        date="",
                        text="Original line",
                    )
                ]
            },
            False,
            " Note: the original message was not quoted because it has no parseable"
            " From address or Date header.",
        ),
        (
            RuntimeError("fetch failed"),
            False,
            " Note: the original message was not quoted because the message being"
            " replied to could not be loaded from the thread.",
        ),
    ],
    ids=["no-date", "fetch-failed"],
)
async def test_reply_with_attachment_quotes_or_reports(
    tool: _ReplyTool,
    thread: _ThreadFetch,
    quoted: bool,
    note: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALLOWED_FILE_DIRS", str(tmp_path))
    attachment_path = tmp_path / "sample.txt"
    attachment_path.write_text("hello attachment", encoding="utf-8")
    service = _reply_quote_service(thread)

    result = await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Meeting tomorrow",
        body="Thanks!",
        thread_id="thread123",
        include_signature=False,
        quote_original=True,
        body_format="html",
        attachments=[{"path": str(attachment_path)}],
    )

    assert ("Original line" in _reply_quote_html(service, tool)) is quoted
    assert result.endswith(f"with 1 attachment(s)! {_RESULT_ID[tool]}{note}")


_PDF_ATTACHMENT = {
    "filename": "a.pdf",
    "content": "cGRmMQ==",
    "mime_type": "application/pdf",
}


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_reply_with_attachment_uses_web_quote_trail(
    tool: _ReplyTool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WORKSPACE_MCP_GMAIL_TIMEZONE", raising=False)
    service = _reply_quote_service(
        {
            "messages": [
                _thread_message(
                    "<parent@example.com>",
                    from_value="Alice Example <alice@example.com>",
                    text="Original plain text",
                    html="<p>Original html</p>",
                )
            ]
        }
    )

    await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="alice@example.com",
        subject="Meeting tomorrow",
        body="Thanks!",
        thread_id="thread123",
        include_signature=False,
        quote_original=True,
        attachments=[_PDF_ATTACHMENT],
    )

    message = _reply_message(service, tool)
    plain_body = message.get_body(preferencelist=("plain",)).get_content()
    assert 'class="gmail_quote' in _reply_quote_html(service, tool)
    assert (
        "On Sat, 28 Mar 2026 at 10:00, Alice Example <alice@example.com> wrote:"
        in plain_body
    )
    assert "> Original plain text" in plain_body
    assert [part.get_filename() for part in message.iter_attachments()] == ["a.pdf"]


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_html_body_with_attachment_honors_direction(tool: _ReplyTool) -> None:
    service = _reply_quote_service({"messages": []})

    await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="alice@example.com",
        subject="Hello",
        body="<p>Hello</p>",
        body_format="html",
        direction="rtl",
        include_signature=False,
        attachments=[_PDF_ATTACHMENT],
    )

    assert _reply_quote_html(service, tool).startswith('<div dir="rtl"><p>Hello</p>')


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_reply_with_attachment_signs_above_the_quote(tool: _ReplyTool) -> None:
    service = _reply_quote_service(_QUOTABLE_THREAD)
    send_as = service.users.return_value.settings.return_value.sendAs.return_value
    send_as.list.return_value.execute.return_value["sendAs"][0]["signature"] = (
        "<div>Jane Doe</div>"
    )

    await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="alice@example.com",
        subject="Meeting tomorrow",
        body="Thanks!",
        thread_id="thread123",
        include_signature=True,
        quote_original=True,
        attachments=[_PDF_ATTACHMENT],
    )

    html_body = _reply_quote_html(service, tool)
    assert (
        html_body.index("Thanks!")
        < html_body.index("Jane Doe")
        < html_body.index("gmail_quote")
    )


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_reply_is_not_refused_when_nothing_hidden_was_skipped(
    tool: _ReplyTool,
) -> None:
    draft = _thread_message("<draft@example.com>")
    draft["labelIds"] = ["DRAFT"]
    service = _reply_quote_service({"messages": [draft]})

    result = await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Meeting tomorrow",
        body="Thanks!",
        thread_id="thread123",
        include_signature=False,
        quote_original=False,
    )

    assert result.endswith(_RESULT_ID[tool])


def _sent_or_drafted_message(service: Mock, tool: Any) -> Any:
    users = service.users.return_value
    if tool is send_gmail_message:
        raw = users.messages.return_value.send.call_args.kwargs["body"]["raw"]
    else:
        raw = users.drafts.return_value.create.call_args.kwargs["body"]["message"][
            "raw"
        ]
    return _parse_raw_message(raw)


_SKIPPED_ONE_NOTE = (
    " Note: skipped 1 newer Trash/Spam message(s); to reply to one, pass its "
    "Message-ID as in_reply_to."
)


@pytest.mark.asyncio
@_REPLY_TOOLS
@pytest.mark.parametrize("with_attachment", [False, True])
async def test_reply_reports_newer_trashed_messages_it_skipped(
    tool: _ReplyTool,
    with_attachment: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    visible = _thread_message("<visible@example.com>")
    trashed = _thread_message(
        "<trashed@example.com>", in_reply_to="<visible@example.com>"
    )
    trashed["labelIds"] = ["TRASH"]
    service = _reply_quote_service({"messages": [visible, trashed]})
    attachments = None
    if with_attachment:
        monkeypatch.setenv("ALLOWED_FILE_DIRS", str(tmp_path))
        attachment_path = tmp_path / "sample.txt"
        attachment_path.write_text("hello attachment", encoding="utf-8")
        attachments = [{"path": str(attachment_path)}]

    result = await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Meeting tomorrow",
        body="Thanks!",
        thread_id="thread123",
        include_signature=False,
        quote_original=False,
        attachments=attachments,
    )

    assert _sent_or_drafted_message(service, tool)["In-Reply-To"] == (
        "<visible@example.com>"
    )
    assert result.endswith(f"{_RESULT_ID[tool]}{_SKIPPED_ONE_NOTE}")


@pytest.mark.asyncio
async def test_draft_update_reports_newer_trashed_messages_it_skipped() -> None:
    trashed = _thread_message(
        "<trashed@example.com>", in_reply_to="<visible@example.com>"
    )
    trashed["labelIds"] = ["TRASH"]
    service = _reply_quote_service(
        {"messages": [_thread_message("<visible@example.com>"), trashed]}
    )
    service.users().drafts().get().execute.return_value = {
        "id": "draft_reply",
        "message": {"id": "m-1", "threadId": "thread123", "payload": {}},
    }

    result = await _unwrap(draft_gmail_message)(
        service=service,
        user_google_email="user@example.com",
        action="update",
        draft_id="draft_reply",
        body="Thanks!",
        thread_id="thread123",
        include_signature=False,
    )

    update = service.users.return_value.drafts.return_value.update
    raw = update.call_args.kwargs["body"]["message"]["raw"]
    assert _parse_raw_message(raw)["In-Reply-To"] == "<visible@example.com>"
    assert f"Draft ID: draft_reply{_SKIPPED_ONE_NOTE}" in result


def _trashed_only_thread() -> dict[str, Any]:
    trashed = _thread_message("<trashed@example.com>")
    trashed["labelIds"] = ["TRASH"]
    spam = _thread_message("<spam@example.com>", in_reply_to="<trashed@example.com>")
    spam["labelIds"] = ["SPAM"]
    return {"messages": [trashed, spam]}


@pytest.mark.asyncio
@_REPLY_TOOLS
@pytest.mark.parametrize("subject", [None, "Meeting tomorrow"])
async def test_reply_in_thread_with_every_message_hidden_names_the_cause(
    tool: _ReplyTool, subject: str | None
) -> None:
    service = _reply_quote_service(_trashed_only_thread())

    with pytest.raises(UserInputError) as excinfo:
        await _unwrap(tool)(
            service=service,
            user_google_email="user@example.com",
            to="ada@example.com",
            subject=subject,
            body="Thanks!",
            thread_id="thread123",
            include_signature=False,
            quote_original=False,
        )

    message = str(excinfo.value)
    assert "Thread 'thread123' has no message outside Trash and Spam" in message
    assert "in_reply_to" in message
    assert "subject" not in message
    users = service.users.return_value
    users.messages.return_value.send.return_value.execute.assert_not_called()
    users.drafts.return_value.create.return_value.execute.assert_not_called()


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_explicit_in_reply_to_still_replies_to_a_hidden_message(
    tool: _ReplyTool,
) -> None:
    service = _reply_quote_service(_trashed_only_thread())

    await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        body="Thanks!",
        thread_id="thread123",
        in_reply_to="<trashed@example.com>",
        include_signature=False,
        quote_original=False,
    )

    parsed = _sent_or_drafted_message(service, tool)
    assert parsed["In-Reply-To"] == "<trashed@example.com>"
    assert parsed["Subject"] == "Re: Meeting tomorrow"


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_visible_target_without_subject_keeps_the_subject_error(
    tool: _ReplyTool,
) -> None:
    service = _reply_quote_service(
        {"messages": [_thread_message("<visible@example.com>", subject="")]}
    )

    with pytest.raises(UserInputError, match="Could not inherit a subject"):
        await _unwrap(tool)(
            service=service,
            user_google_email="user@example.com",
            to="ada@example.com",
            body="Thanks!",
            thread_id="thread123",
            include_signature=False,
            quote_original=False,
        )


def _sent_or_drafted_from(service: Mock, tool: Any) -> str:
    return str(_sent_or_drafted_message(service, tool)["From"])


def _mock_gmail_service_with_aliases() -> Mock:
    service = _mock_gmail_service()
    send_as = service.users.return_value.settings.return_value.sendAs.return_value
    send_as.list.return_value.execute.return_value["sendAs"] += [
        {"sendAsEmail": "Alias@Example.com", "displayName": "Alias Person"},
        {"sendAsEmail": "blank@example.com", "displayName": "  "},
    ]
    return service


_SIGNATURE_OFF_CASES = pytest.mark.parametrize(
    ("tool", "extra", "sender", "name"),
    [
        (send_gmail_message, {}, "user@example.com", "Example User"),
        (
            send_gmail_message,
            {"from_email": "alias@example.com"},
            "alias@example.com",
            "Alias Person",
        ),
        (
            draft_gmail_message,
            {"from_email": "alias@example.com"},
            "alias@example.com",
            "Alias Person",
        ),
    ],
    ids=["send", "send-alias", "draft-alias"],
)


async def _call_without_signature(tool: Any, service: Mock, **extra: Any) -> None:
    await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Hello",
        body="Hi",
        include_signature=False,
        **extra,
    )


@pytest.mark.asyncio
@_SIGNATURE_OFF_CASES
async def test_signature_off_still_writes_the_send_as_display_name(
    tool, extra, sender, name
):
    service = _mock_gmail_service_with_aliases()

    await _call_without_signature(tool, service, **extra)

    assert _sent_or_drafted_from(service, tool) == f"{name} <{sender}>"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [send_gmail_message, draft_gmail_message])
@pytest.mark.parametrize("from_email", ["blank@example.com", "other@example.com"])
async def test_signature_off_blank_or_unlisted_alias_gets_no_name(tool, from_email):
    service = _mock_gmail_service_with_aliases()

    await _call_without_signature(tool, service, from_email=from_email)

    assert _sent_or_drafted_from(service, tool) == from_email


@pytest.mark.asyncio
async def test_send_as_display_name_strips_whitespace() -> None:
    service = _mock_gmail_service_with_aliases()

    assert await gmail_tools._send_as_display_name(service, "blank@example.com") == ""


@pytest.mark.asyncio
@_SIGNATURE_OFF_CASES
@pytest.mark.parametrize(
    "error",
    [
        HttpError(httplib2.Response({"status": 403}), b"insufficient scope"),
        HttpError(httplib2.Response({"status": 500}), b"backend error"),
        RuntimeError("settings down"),
    ],
    ids=["403", "500", "other"],
)
async def test_signature_off_unreadable_send_as_leaves_from_bare(
    tool, extra, sender, name, error
):
    service = _mock_gmail_service_with_aliases()
    service.users().settings().sendAs().list().execute.side_effect = error

    await _call_without_signature(tool, service, **extra)

    assert _sent_or_drafted_from(service, tool) == sender


@pytest.mark.asyncio
@_SIGNATURE_OFF_CASES
async def test_signature_off_with_from_name_skips_the_settings_lookup(
    tool, extra, sender, name
):
    service = _mock_gmail_service_with_aliases()

    await _call_without_signature(tool, service, from_name="Ada Sender", **extra)

    assert _sent_or_drafted_from(service, tool) == f"Ada Sender <{sender}>"
    service.users().settings().sendAs().list.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_signature", [True, False])
async def test_send_forward_unreadable_send_as_leaves_from_bare(include_signature):
    service = _mock_gmail_service()
    service.users().messages().get().execute.return_value = _thread_message(
        "original", text="Original body"
    )
    service.users().settings().sendAs().list().execute.side_effect = HttpError(
        httplib2.Response({"status": 500}), b"backend error"
    )

    await _unwrap(send_gmail_message)(
        service=service,
        user_google_email="user@example.com",
        to="recipient@example.com",
        forward_message_id="original",
        include_signature=include_signature,
    )

    assert _sent_or_drafted_from(service, send_gmail_message) == "user@example.com"
