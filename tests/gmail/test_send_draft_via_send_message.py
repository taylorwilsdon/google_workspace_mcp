"""send_gmail_message(draft_id=...) - sending an existing draft, zero new tools.

The "commit" half of compose-review-send lives as a parameter on the EXISTING
send tool, not as a separate tool: drafts.send is surfaced behind draft_id.
The draft already carries its content, so combining draft_id with any content
or addressing argument is rejected by name before any API call.
"""

import base64
import os
import sys
from unittest.mock import Mock

import pytest
from fastmcp.exceptions import ToolError as ToolExecutionError
from googleapiclient.errors import HttpError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from auth.scopes import (  # noqa: E402
    GMAIL_COMPOSE_SCOPE,
    GMAIL_MODIFY_SCOPE,
    GMAIL_READONLY_SCOPE,
    GMAIL_SEND_SCOPE,
)
from core.recipient_allowlist import (  # noqa: E402
    ALLOWLIST_ENV,
    RecipientNotAllowedError,
)
from core.utils import UserInputError  # noqa: E402
from gmail.gmail_tools import send_gmail_message  # noqa: E402


def _unwrap(tool):
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


class _FakeResp:
    def __init__(self, status: int):
        self.status = status
        self.reason = "Not Found" if status == 404 else "Error"


def _http_error(status: int, content: bytes = b"{}") -> HttpError:
    return HttpError(_FakeResp(status), content)


async def _send(service, **kwargs):
    kwargs.setdefault("user_google_email", "user@example.com")
    return await _unwrap(send_gmail_message)(service=service, **kwargs)


@pytest.mark.asyncio
class TestSendDraft:
    async def test_sends_via_drafts_send_with_exact_call(self):
        service = Mock()
        service.users().drafts().send().execute.return_value = {
            "id": "m-9",
            "threadId": "t-9",
        }
        service.users().drafts().send.reset_mock()

        result = await _send(service, draft_id="r-1")

        service.users().drafts().send.assert_called_once_with(
            userId="me", body={"id": "r-1"}
        )
        service.users().messages().send.assert_not_called()
        assert "Draft r-1 sent" in result and "m-9" in result

    async def test_not_found_becomes_actionable_error(self):
        """The guidance has to be true as well as actionable.

        drafts.list is the only call that reads the drafts resource, so
        draft_gmail_message(action='list') is the only way to recover a Draft
        ID. search_gmail_messages returns Message IDs and Thread IDs, which
        drafts.send/update/delete all reject - naming it here would send the
        model to fetch an identifier that tool cannot emit, so the absence is
        asserted as well as the presence."""
        service = Mock()
        service.users().drafts().send().execute.side_effect = _http_error(404)

        with pytest.raises(UserInputError, match=r"action='list'") as exc:
            await _send(service, draft_id="r-gone")
        assert "search_gmail_messages" not in str(exc.value)
        assert "in:drafts" not in str(exc.value)

    @pytest.mark.parametrize(
        "scopes",
        [[GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE], []],
        ids=["read-and-send", "none"],
    )
    async def test_a_credential_without_compose_is_refused_before_the_call(
        self, scopes
    ):
        """gmail.compose is not required by the decorator, so ordinary sends need
        no re-consent; the draft path checks it itself."""
        service = Mock()
        service._http.credentials.scopes = scopes

        with pytest.raises(UserInputError, match="gmail.compose"):
            await _send(service, draft_id="r-1")

        service.users.assert_not_called()

    @pytest.mark.parametrize("scope", [GMAIL_COMPOSE_SCOPE, GMAIL_MODIFY_SCOPE])
    async def test_a_credential_covering_compose_sends(self, scope):
        service = Mock()
        service._http.credentials.scopes = [scope]
        service.users().drafts().send().execute.return_value = {"id": "m-9"}

        assert "m-9" in await _send(service, draft_id="r-1")

    async def test_a_server_error_is_reported_as_ambiguous_not_retried(self):
        """A 5xx may arrive after Gmail delivered the draft. Like
        send_message_once, drafts.send is never retried, and the caller is told
        to check before sending again."""
        service = Mock()
        service.users().drafts().send().execute.side_effect = _http_error(500)
        service.users().drafts().send().execute.reset_mock()

        with pytest.raises(ToolExecutionError, match="may already have been delivered"):
            await _send(service, draft_id="r-1")

        service.users().drafts().send().execute.assert_called_once_with(num_retries=0)

    async def test_a_transport_error_is_reported_as_ambiguous(self):
        service = Mock()
        service.users().drafts().send().execute.side_effect = TimeoutError("timed out")

        with pytest.raises(ToolExecutionError, match="may already have been delivered"):
            await _send(service, draft_id="r-1")

    @pytest.mark.parametrize("status", [400, 403, 409])
    async def test_other_client_errors_pass_through(self, status):
        service = Mock()
        service.users().drafts().send().execute.side_effect = _http_error(status)

        with pytest.raises(HttpError):
            await _send(service, draft_id="r-1")

    async def test_content_args_alongside_draft_id_rejected_by_name(self):
        """The draft is sent AS-IS; content args would be silently ignored, so
        they are rejected before any API call, pointing at action='update'."""
        service = Mock()

        with pytest.raises(UserInputError, match=r"body, subject.*action='update'"):
            await _send(service, draft_id="r-1", subject="New", body="Text")

        service.users.assert_not_called()

    async def test_priority_alongside_draft_id_rejected(self):
        service = Mock()

        with pytest.raises(UserInputError, match="priority"):
            await _send(service, draft_id="r-1", priority="high")

        service.users.assert_not_called()

    async def test_forward_alongside_draft_id_rejected(self):
        service = Mock()

        with pytest.raises(UserInputError, match="forward_message_id"):
            await _send(service, draft_id="r-1", forward_message_id="m-2")

        service.users.assert_not_called()


def _draft_service(headers: str):
    """A Gmail mock holding one draft in thread t-1 with the given headers."""
    raw = f"{headers}\r\nSubject: Hi\r\n\r\nBody\r\n".encode()
    service = Mock()
    drafts = service.users().drafts()
    drafts.get().execute.return_value = {
        "message": {
            "raw": base64.urlsafe_b64encode(raw).decode(),
            "threadId": "t-1",
        }
    }
    drafts.send().execute.return_value = {"id": "m-1"}
    drafts.send.reset_mock()
    return service, drafts, raw


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        "To: mum@example.com\r\nBcc: Stranger <stranger@x.com>",
        "To: mum@example.com\r\nTo: stranger@x.com",
        "To: mum@example.com,\r\n stranger@x.com",
        "To: mum@example.com\r\nResent-To: stranger@x.com",
    ],
)
async def test_draft_with_an_unlisted_recipient_is_not_sent(monkeypatch, headers):
    """Every recipient header of the stored draft is checked."""
    monkeypatch.setenv(ALLOWLIST_ENV, "*@example.com")
    service, drafts, _ = _draft_service(headers)
    with pytest.raises(RecipientNotAllowedError, match="stranger@x.com"):
        await _send(service, draft_id="r-1")
    drafts.send.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply_header", "thread"),
    [("", {}), ("\r\nIn-Reply-To: <a@b>", {"threadId": "t-1"})],
)
async def test_the_checked_draft_bytes_are_sent(monkeypatch, reply_header, thread):
    """The send carries the checked content, not just the draft ID."""
    monkeypatch.setenv(ALLOWLIST_ENV, "*@example.com")
    service, drafts, raw = _draft_service(f"To: mum@example.com{reply_header}")
    await _send(service, draft_id="r-1")
    message = drafts.send.call_args.kwargs["body"]["message"]
    assert base64.urlsafe_b64decode(message.pop("raw")) == raw
    assert message == thread


@pytest.mark.asyncio
async def test_an_uncheckable_draft_is_not_sent(monkeypatch):
    """A draft whose content cannot be read is refused."""
    monkeypatch.setenv(ALLOWLIST_ENV, "*@example.com")
    service, drafts, _ = _draft_service("To: mum@example.com")
    drafts.get().execute.return_value = {"message": {}}
    with pytest.raises(UserInputError, match="was not sent"):
        await _send(service, draft_id="r-1")
    drafts.send.assert_not_called()


@pytest.mark.asyncio
async def test_draft_is_sent_by_id_without_an_allowlist(monkeypatch):
    """With the feature off the draft is neither fetched nor resent."""
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
    service, drafts, _ = _draft_service("To: stranger@x.com")
    drafts.get.reset_mock()
    await _send(service, draft_id="r-1")
    drafts.get.assert_not_called()
    drafts.send.assert_called_once_with(userId="me", body={"id": "r-1"})
