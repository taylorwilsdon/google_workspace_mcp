from typing import Any, Callable, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.utils import UserInputError
from gmail.gmail_tools import get_gmail_thread_content


def _unwrap(tool: Any) -> Callable[..., Any]:
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _message(message_id: str, labels: List[str], **headers: str) -> Dict[str, Any]:
    return {
        "id": message_id,
        "threadId": "t1",
        "labelIds": labels,
        "internalDate": "1700000000000",
        "snippet": f"snippet {message_id}",
        "payload": {
            "headers": [{"name": k, "value": v} for k, v in headers.items()],
            "mimeType": "text/plain",
            "body": {"data": "Qk9EWSBURVhU"},
        },
    }


def _service(messages: List[Dict[str, Any]]) -> MagicMock:
    service = MagicMock()
    threads = service.users.return_value.threads.return_value
    threads.get.return_value.execute.return_value = {"id": "t1", "messages": messages}
    return service


async def _call(service: MagicMock, **kwargs: Any) -> Any:
    return await _unwrap(get_gmail_thread_content)(
        service=service, thread_id="t1", user_google_email="me@example.com", **kwargs
    )


@pytest.mark.asyncio
async def test_metadata_lists_ids_headers_labels_and_snippet_without_bodies() -> None:
    service = _service(
        [
            _message(
                "m1",
                ["INBOX"],
                From="a@example.com",
                To="me@example.com",
                Subject="Hi",
                Date="d1",
            ),
            _message(
                "m2", ["DRAFT"], From="me@example.com", Subject="Re: Hi", Date="d2"
            ),
        ]
    )

    with patch(
        "gmail.gmail_tools.fetch_attachment_backed_bodies", new=AsyncMock()
    ) as fetch_bodies:
        content = await _call(service, format="metadata")

    service.users.return_value.threads.return_value.get.assert_called_once_with(
        userId="me",
        id="t1",
        format="metadata",
        metadataHeaders=["Subject", "From", "To", "Cc", "Date"],
    )
    fetch_bodies.assert_not_awaited()
    assert content.startswith("Thread ID: t1\nMessages: 2\n")
    assert "=== Message 1 ===\nMessage ID: m1\nSubject: Hi\nFrom: a@example.com" in (
        content
    )
    assert "=== Message 2 [DRAFT, NOT SENT] ===\nMessage ID: m2" in content
    assert (
        "Received: 2023-11-14T22:13:20+00:00\nLabels: INBOX\nSnippet: snippet m1"
        in content
    )
    assert "To: me@example.com" in content
    assert "BODY TEXT" not in content


@pytest.mark.asyncio
async def test_default_format_still_fetches_full_thread_with_bodies() -> None:
    service = _service([_message("m1", ["INBOX"], From="a@example.com")])

    with patch(
        "gmail.gmail_tools.fetch_attachment_backed_bodies", new=AsyncMock()
    ) as fetch_bodies:
        content = await _call(service)

    service.users.return_value.threads.return_value.get.assert_called_once_with(
        userId="me", id="t1", format="full"
    )
    fetch_bodies.assert_awaited_once()
    assert "BODY TEXT" in content


@pytest.mark.parametrize(
    "options",
    [{"body_format": "html"}, {"body_format": "raw"}, {"include_links": True}],
)
@pytest.mark.asyncio
async def test_metadata_rejects_body_options(options: Dict[str, Any]) -> None:
    service = _service([])

    with pytest.raises(UserInputError, match="requires? format='full'"):
        await _call(service, format="metadata", **options)

    service.users.return_value.threads.return_value.get.assert_not_called()


@pytest.mark.asyncio
async def test_metadata_empty_thread() -> None:
    content = await _call(_service([]), format="metadata")

    assert content == "No messages found in thread 't1'."


@pytest.mark.asyncio
async def test_metadata_with_analysis_reports_last_sender() -> None:
    service = _service(
        [
            _message("m1", ["INBOX"], From="me@example.com", Date="d1"),
            _message("m2", ["INBOX"], From="vendor@example.com", Date="d2"),
        ]
    )

    result = await _call(service, format="metadata", include_analysis=True)

    assert "Message ID: m2" in result["content"]
    assert result["analysis"]["last_sender"] == "vendor@example.com"
