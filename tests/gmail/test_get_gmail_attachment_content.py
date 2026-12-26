"""
Tests for ``get_gmail_attachment_content``, in particular the ``return_base64``
option added for sandboxed clients that cannot reach the MCP server's
localhost download URLs or local file paths.
"""

import base64
import json
from typing import Any, Callable
from unittest.mock import DEFAULT, Mock, call

import pytest

import gmail.gmail_tools as gmail_tools
from core.attachment_storage import AttachmentStorage
from core.server import server
from core.tool_registry import get_tool_components
from core.utils import UserInputError
from gmail.gmail_tools import (
    _format_base64_content_block,
    get_gmail_attachment_content,
    get_gmail_message_content,
)


def _unwrap(tool: Any) -> Callable[..., Any]:
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _build_mock_service(
    payload: bytes,
    *,
    filename: str = "attachment.bin",
    mime_type: str = "application/octet-stream",
) -> Mock:
    """Build a Mock google-api service returning ``payload`` as an attachment."""
    urlsafe_b64 = base64.urlsafe_b64encode(payload).decode("ascii")

    mock_service = Mock()

    # attachments().get(...).execute() returns the raw attachment dict
    mock_service.users().messages().attachments().get().execute.return_value = {
        "size": len(payload),
        "data": urlsafe_b64,
    }

    # messages().get(...).execute() is called to resolve filename/mime;
    # return a payload with a single matching part.
    mock_service.users().messages().get().execute.return_value = {
        "payload": {
            "parts": [
                {
                    "filename": filename,
                    "mimeType": mime_type,
                    "body": {"attachmentId": "att-123", "size": len(payload)},
                }
            ],
        },
    }

    return mock_service


@pytest.fixture
def message_with_two_attachments() -> Mock:
    service = _build_mock_service(b"approved file")
    message = service.users().messages().get().execute.return_value
    message["payload"]["headers"] = [
        {"name": "From", "value": "Sender <sender@example.com>"},
        {"name": "Subject", "value": "Two files"},
        {"name": "Date", "value": "Fri, 18 Dec 2026 09:00:00 +0000"},
    ]
    message["payload"]["parts"] = [
        {
            "partId": "0",
            "filename": "cover.pdf",
            "mimeType": "application/pdf",
            "body": {"attachmentId": "other-id", "size": 900},
        },
        {
            "partId": "1",
            "mimeType": "multipart/mixed",
            "parts": [
                {
                    "partId": "1.0",
                    "filename": "invoice.pdf",
                    "mimeType": "application/pdf",
                    "body": {"attachmentId": "current-id", "size": 13},
                }
            ],
        },
    ]
    service.users().messages().reset_mock()
    return service


@pytest.mark.asyncio
async def test_preview_returns_only_selected_attachment_metadata(
    message_with_two_attachments,
) -> None:
    service = message_with_two_attachments
    response = await _unwrap(get_gmail_message_content)(
        service,
        "message-id",
        "mailbox@example.com",
        format="metadata",
        attachment_part_id="1.0",
    )
    metadata = json.loads(response)
    assert metadata["filename"] == "invoice.pdf"
    assert metadata["mime_type"] == "application/pdf"
    assert metadata["size_bytes"] == 13
    assert metadata["account"] == "mailbox@example.com"
    assert metadata["headers"]["From"] == "Sender <sender@example.com>"
    assert metadata["headers"]["Subject"] == "Two files"
    assert metadata["headers"]["Date"] == "Fri, 18 Dec 2026 09:00:00 +0000"
    assert metadata["message_url"].endswith(
        "authuser=mailbox@example.com#all/message-id"
    )
    assert "cover.pdf" not in response
    assert "current-id" not in response
    messages = service.users().messages()
    messages.attachments.assert_not_called()
    assert "attachmentId,size" in messages.get.call_args.kwargs["fields"]
    assert "data" not in messages.get.call_args.kwargs["fields"]


@pytest.mark.asyncio
async def test_download_uses_same_mime_part_as_preview(
    message_with_two_attachments, isolated_attachment_env
) -> None:
    service = message_with_two_attachments
    response = await _unwrap(get_gmail_attachment_content)(
        service,
        "message-id",
        "other-id",
        "mailbox@example.com",
        attachment_part_id="1.0",
    )
    assert "Filename: invoice.pdf" in response
    service.users().messages().attachments().get.assert_called_once_with(
        userId="me", messageId="message-id", id="current-id"
    )


@pytest.mark.asyncio
async def test_missing_mime_part_fails_without_downloading_another_file(
    message_with_two_attachments,
) -> None:
    service = message_with_two_attachments
    with pytest.raises(UserInputError, match="not a downloadable attachment"):
        await _unwrap(get_gmail_attachment_content)(
            service,
            "message-id",
            "other-id",
            "mailbox@example.com",
            attachment_part_id="9",
        )
    service.users().messages().attachments.assert_not_called()


@pytest.mark.asyncio
async def test_deep_attachment_metadata_expands_projection_for_preview_and_download(
    message_with_two_attachments, isolated_attachment_env
) -> None:
    service = message_with_two_attachments
    messages = service.users().messages()
    original_payload = messages.get().execute.return_value["payload"]
    cover, container = original_payload["parts"]
    selected = container["parts"][0]

    def nested(part: dict, wrappers: int) -> dict:
        for _ in range(wrappers):
            part = {"mimeType": "multipart/mixed", "parts": [part]}
        return {"payload": {**original_payload, "parts": [cover, part]}}

    # At depth seven Gmail returns only the MIME type. The full metadata for
    # the attachment at depth eight only arrives with a deeper projection.
    shallow = nested({"mimeType": "multipart/mixed"}, 6)
    deep = nested(selected, 7)

    def get_projected_message(**kwargs: Any) -> Mock:
        fields = kwargs["fields"]
        assert "data" not in fields
        assert "parts(mimeType)" in fields
        payload = deep if fields.count("parts(") > 7 else shallow
        return Mock(execute=Mock(return_value=payload))

    messages.get.reset_mock()
    messages.get.side_effect = get_projected_message
    preview = await _unwrap(get_gmail_message_content)(
        service,
        "message-id",
        "mailbox@example.com",
        format="metadata",
        attachment_part_id="1.0",
    )
    assert json.loads(preview)["filename"] == "invoice.pdf"
    messages.attachments.assert_not_called()

    for selector in ({"attachment_part_id": "1.0"}, {"attachment_index": 1}):
        result = await _unwrap(get_gmail_attachment_content)(
            service, "message-id", "stale-id", "mailbox@example.com", **selector
        )
        assert "Filename: invoice.pdf" in result
    assert messages.attachments().get.call_args_list == [
        call(userId="me", messageId="message-id", id="current-id"),
        call(userId="me", messageId="message-id", id="current-id"),
    ]
    assert [
        request.kwargs["fields"].count("parts(")
        for request in messages.get.call_args_list
    ] == [7, 13, 7, 13, 7, 13]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit, expected_downloads", [(12, 0), (13, 1)])
async def test_size_limit_errors_name_resolved_part_attachment(
    message_with_two_attachments,
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
    expected_downloads: int,
) -> None:
    service = message_with_two_attachments
    monkeypatch.setenv("WORKSPACE_MCP_MAX_FILE_BYTES", str(limit))
    download = service.users().messages().attachments().get
    download.return_value.execute.return_value["size"] = 14

    result = await _unwrap(get_gmail_attachment_content)(
        service,
        "message-id",
        "stale-id",
        "mailbox@example.com",
        attachment_part_id="1.0",
    )
    assert result.startswith('Error: "invoice.pdf" (ID: current-id)')
    assert download.call_count == expected_downloads


@pytest.fixture
def isolated_attachment_env(tmp_path, monkeypatch):
    """Route attachment storage to a temp dir and force HTTP (not stateless) mode."""
    import core.attachment_storage as storage_module
    import auth.oauth_config as oauth_config_module

    monkeypatch.setattr(storage_module, "STORAGE_DIR", tmp_path)
    monkeypatch.setattr(oauth_config_module, "is_stateless_mode", lambda: False)
    # Patch the shared config state rather than one module's reference to the
    # getter; otherwise stdio mode starts a real callback listener on port 8000.
    monkeypatch.setattr(
        oauth_config_module.get_oauth_config(), "_transport_mode", "streamable-http"
    )
    monkeypatch.delenv("WORKSPACE_MCP_FILES_GCS_BUCKET", raising=False)

    # Reset the cached module-level storage singleton so our patched
    # STORAGE_DIR actually takes effect.
    monkeypatch.setattr(storage_module, "_attachment_storage", None, raising=False)

    return tmp_path


def test_get_gmail_attachment_content_schema_includes_optional_controls():
    """Published schema should expose base64 and stable attachment selection."""
    components = get_tool_components(server)
    schema = components[get_gmail_attachment_content.__name__].parameters["properties"]

    assert "return_base64" in schema
    assert schema["return_base64"]["type"] == "boolean"
    assert schema["return_base64"]["default"] is False
    assert "attachment_index" in schema
    assert schema["attachment_index"]["default"] is None


def test_format_base64_content_block_converts_urlsafe_to_standard():
    """Helper should convert URL-safe base64 (Gmail API) to standard base64."""
    # Payload whose base64 produces characters that differ between alphabets
    # (the '+' vs '-' and '/' vs '_' substitutions kick in for certain bytes).
    payload = bytes(range(256))
    urlsafe_b64 = base64.urlsafe_b64encode(payload).decode("ascii")

    lines = _format_base64_content_block(urlsafe_b64)

    assert len(lines) == 2
    assert "Base64 content" in lines[0]
    assert "standard base64" in lines[0]

    standard_b64 = lines[1]
    # Standard alphabet must round-trip back to the original bytes.
    assert base64.b64decode(standard_b64) == payload


def test_format_base64_content_block_handles_invalid_input_gracefully():
    """Invalid base64 shouldn't raise — it should return a warning line."""
    lines = _format_base64_content_block("not valid base64 !!!")

    assert len(lines) == 1
    assert "Could not include base64 content" in lines[0]


@pytest.mark.asyncio
async def test_default_call_omits_base64_content(isolated_attachment_env):
    """Without return_base64, the response should not contain the base64 block (backwards compat)."""
    payload = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    mock_service = _build_mock_service(
        payload, filename="test.png", mime_type="image/png"
    )

    result = await _unwrap(get_gmail_attachment_content)(
        service=mock_service,
        message_id="msg-1",
        attachment_id="att-123",
        user_google_email="user@example.com",
    )

    assert "Attachment downloaded successfully!" in result
    assert "📦 Base64 content" not in result
    assert "standard base64" not in result


@pytest.mark.asyncio
async def test_uncapped_stateless_download_skips_metadata_preflight(monkeypatch):
    """An unset cap preserves the historical one-request stateless path."""
    monkeypatch.delenv("WORKSPACE_MCP_MAX_FILE_BYTES", raising=False)
    monkeypatch.setattr("auth.oauth_config.is_stateless_mode", lambda: True)
    mock_service = _build_mock_service(b"attachment")
    metadata_execute = mock_service.users().messages().get().execute
    metadata_execute.reset_mock()

    result = await _unwrap(get_gmail_attachment_content)(
        service=mock_service,
        message_id="msg-1",
        attachment_id="att-123",
        user_google_email="user@example.com",
    )

    assert "Attachment downloaded successfully!" in result
    metadata_execute.assert_not_called()


@pytest.mark.asyncio
async def test_rejects_oversized_before_download(monkeypatch, isolated_attachment_env):
    """Declared attachment size should block attachments().get() entirely."""
    monkeypatch.setenv("WORKSPACE_MCP_MAX_FILE_BYTES", "100")
    mock_service = _build_mock_service(
        b"x" * 50, filename="huge.bin", mime_type="application/octet-stream"
    )
    # Metadata declares an oversized attachment.
    mock_service.users().messages().get().execute.return_value = {
        "payload": {
            "parts": [
                {
                    "filename": "huge.bin",
                    "mimeType": "application/octet-stream",
                    "body": {"attachmentId": "att-123", "size": 500},
                }
            ],
        },
    }
    download_execute = mock_service.users().messages().attachments().get().execute
    download_execute.reset_mock()

    result = await _unwrap(get_gmail_attachment_content)(
        service=mock_service,
        message_id="msg-1",
        attachment_id="att-123",
        user_google_email="user@example.com",
    )

    assert result.startswith("Error:")
    assert "huge.bin" in result
    assert "WORKSPACE_MCP_MAX_FILE_BYTES" in result
    download_execute.assert_not_called()


@pytest.mark.asyncio
async def test_cap_uses_index_to_survive_refreshed_attachment_id(
    monkeypatch, isolated_attachment_env
):
    """A metadata refresh may rotate IDs; the emitted ordinal remains usable."""
    monkeypatch.setenv("WORKSPACE_MCP_MAX_FILE_BYTES", "100")
    mock_service = _build_mock_service(b"small payload", filename="report.pdf")
    mock_service.users().messages().get().execute.return_value = {
        "payload": {
            "parts": [
                {
                    "filename": "other.txt",
                    "mimeType": "text/plain",
                    "body": {"attachmentId": "refreshed-other", "size": 4},
                },
                {
                    "filename": "report.pdf",
                    "mimeType": "application/pdf",
                    "body": {"attachmentId": "refreshed-target", "size": 13},
                },
            ]
        }
    }

    result = await _unwrap(get_gmail_attachment_content)(
        service=mock_service,
        message_id="msg-1",
        attachment_id="stale-id",
        attachment_index=1,
        user_google_email="user@example.com",
    )

    assert "Attachment downloaded successfully!" in result
    download_get = mock_service.users().messages().attachments().get
    assert download_get.call_args.kwargs["id"] == "refreshed-target"


@pytest.mark.asyncio
async def test_uncapped_uses_index_to_resolve_filename_when_sizes_tie(
    monkeypatch, isolated_attachment_env
):
    """Without a cap, the ordinal still selects the current ID and filename."""
    monkeypatch.delenv("WORKSPACE_MCP_MAX_FILE_BYTES", raising=False)
    mock_service = _build_mock_service(b"same payload", filename="b.pdf")
    download_get = mock_service.users().messages().attachments().get
    download_get.reset_mock()

    def _reject_stale_ids(**kwargs):
        if kwargs["id"] != "refreshed-b.pdf":
            raise RuntimeError(f"Invalid attachment ID: {kwargs['id']}")
        return DEFAULT

    download_get.side_effect = _reject_stale_ids
    mock_service.users().messages().get().execute.return_value = {
        "payload": {
            "parts": [
                {
                    "filename": name,
                    "mimeType": "application/pdf",
                    "body": {"attachmentId": f"refreshed-{name}", "size": 12},
                }
                for name in ("a.pdf", "b.pdf", "c.pdf")
            ]
        }
    }

    result = await _unwrap(get_gmail_attachment_content)(
        service=mock_service,
        message_id="msg-1",
        attachment_id="stale-id",
        attachment_index=1,
        user_google_email="user@example.com",
    )

    assert "Attachment downloaded successfully!" in result
    assert "Filename: b.pdf" in result
    download_get.assert_called_once()
    assert download_get.call_args.kwargs["id"] == "refreshed-b.pdf"


@pytest.mark.asyncio
async def test_cap_fails_closed_when_deep_attachment_metadata_is_truncated(
    monkeypatch, isolated_attachment_env
):
    """A part beyond the six-level fields mask must not bypass the preflight."""
    monkeypatch.setenv("WORKSPACE_MCP_MAX_FILE_BYTES", "100")
    mock_service = _build_mock_service(b"x" * 500, filename="deep.bin")

    # Model Gmail's response when the requested attachment lives below the
    # finite partial-response projection: parent MIME nodes are present, but
    # the deeper attachment body/size is not returned.
    payload = {}
    cursor = payload
    for _ in range(7):
        child = {"filename": "", "mimeType": "multipart/mixed", "body": {}}
        cursor["parts"] = [child]
        cursor = child
    mock_service.users().messages().get().execute.return_value = {"payload": payload}
    download_execute = mock_service.users().messages().attachments().get().execute
    download_execute.reset_mock()

    result = await _unwrap(get_gmail_attachment_content)(
        service=mock_service,
        message_id="msg-1",
        attachment_id="deep-att",
        user_google_email="user@example.com",
    )

    assert result.startswith("Error: Could not verify the attachment size")
    download_execute.assert_not_called()


@pytest.mark.asyncio
async def test_download_response_reports_sanitized_saved_filename(
    isolated_attachment_env,
):
    """Windows-reserved filename characters should be sanitized before saving."""
    payload = b"attached email bytes"
    mock_service = _build_mock_service(
        payload, filename="RE: Foo?.eml", mime_type="message/rfc822"
    )

    result = await _unwrap(get_gmail_attachment_content)(
        service=mock_service,
        message_id="msg-1",
        attachment_id="att-123",
        user_google_email="user@example.com",
    )

    assert "Filename: RE: Foo?.eml" in result
    assert "Saved filename: RE_ Foo_" in result

    saved_files = list(isolated_attachment_env.iterdir())
    assert len(saved_files) == 1
    assert saved_files[0].name.startswith("RE_ Foo_")
    assert ":" not in saved_files[0].name
    assert "?" not in saved_files[0].name
    assert saved_files[0].read_bytes() == payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "filename", "mime_type"),
    [
        (
            b"\x89PNG\r\n\x1a\n" + b"\xff" * 50 + bytes(range(200)),
            "test.png",
            "image/png",
        ),
        (b"PDF-ish\x00\x01\x02" + b"\xfe\xfd" * 128, "doc.pdf", "application/pdf"),
        (bytes(range(256)), "full-range.bin", "application/octet-stream"),
    ],
)
async def test_return_base64_true_includes_standard_base64_block(
    isolated_attachment_env,
    payload: bytes,
    filename: str,
    mime_type: str,
):
    """With return_base64=True, the response must contain decoded standard base64."""
    mock_service = _build_mock_service(payload, filename=filename, mime_type=mime_type)

    result = await _unwrap(get_gmail_attachment_content)(
        service=mock_service,
        message_id="msg-1",
        attachment_id="att-123",
        user_google_email="user@example.com",
        return_base64=True,
    )

    assert "📦 Base64 content" in result
    assert "standard base64" in result

    # Extract the base64 line (the one right after the header) and verify round-trip.
    lines = result.splitlines()
    header_idx = next(
        (i for i, line in enumerate(lines) if "📦 Base64 content" in line), None
    )
    assert header_idx is not None, (
        "Expected _format_base64_content_block to include the '📦 Base64 content' header"
    )
    standard_b64 = lines[header_idx + 1].strip()

    assert base64.b64decode(standard_b64) == payload


@pytest.mark.asyncio
async def test_return_base64_preserves_file_save_behavior(isolated_attachment_env):
    """return_base64 should be additive: file is still saved and path/URL still returned."""
    payload = b"additive behavior check " + bytes(range(100))
    mock_service = _build_mock_service(payload, filename="doc.bin")

    result = await _unwrap(get_gmail_attachment_content)(
        service=mock_service,
        message_id="msg-1",
        attachment_id="att-123",
        user_google_email="user@example.com",
        return_base64=True,
    )

    # Still returns the normal HTTP-mode output...
    assert "Attachment downloaded successfully!" in result
    assert "Download URL" in result
    # ...and includes the base64 block.
    assert "📦 Base64 content" in result


@pytest.mark.asyncio
async def test_save_failure_marks_span_as_degraded(
    isolated_attachment_env, monkeypatch
):
    error = OSError(30, "Read-only file system")
    monkeypatch.setattr(AttachmentStorage, "save_attachment", Mock(side_effect=error))
    record = Mock()
    monkeypatch.setattr(gmail_tools, "record_degraded_failure", record)

    result = await _unwrap(get_gmail_attachment_content)(
        service=_build_mock_service(b"payload"),
        message_id="msg-1",
        attachment_id="att-123",
        user_google_email="user@example.com",
    )

    assert "Failed to save attachment file. Showing preview instead." in result
    record.assert_called_once_with(error)


@pytest.mark.asyncio
async def test_resolves_correct_filename_for_nested_smime_attachment(
    isolated_attachment_env,
):
    """Resolve a nested attachment instead of its top-level S/MIME signature."""
    payload = b"%PDF-1.4 fake pdf bytes" + bytes(range(200))
    mock_service = _build_mock_service(payload)

    def messages_get(**kwargs):
        mixed_part = {"mimeType": "multipart/mixed"}
        if kwargs["fields"].count("parts(") >= 2:
            mixed_part["parts"] = [
                {
                    "filename": "statement.pdf",
                    "mimeType": "application/pdf",
                    "body": {
                        "attachmentId": "att-pdf-123",
                        "size": len(payload),
                    },
                }
            ]
        return Mock(
            execute=Mock(
                return_value={
                    "payload": {
                        "mimeType": "multipart/signed",
                        "parts": [
                            mixed_part,
                            {
                                "filename": "smime.p7s",
                                "mimeType": "application/pkcs7-signature",
                                "body": {"attachmentId": "sig-456", "size": 4771},
                            },
                        ],
                    }
                }
            )
        )

    metadata_get = Mock(side_effect=messages_get)
    mock_service.users().messages().get = metadata_get

    result = await _unwrap(get_gmail_attachment_content)(
        service=mock_service,
        message_id="msg-1",
        attachment_id="att-pdf-123",
        user_google_email="user@example.com",
    )

    assert "Filename: statement.pdf" in result
    assert "smime.p7s" not in result
    metadata_get.assert_called_once()
    assert "data" not in metadata_get.call_args.kwargs["fields"]

    saved_files = list(isolated_attachment_env.iterdir())
    assert len(saved_files) == 1
    assert saved_files[0].suffix == ".pdf"
    assert saved_files[0].read_bytes() == payload
