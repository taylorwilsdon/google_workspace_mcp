"""Tests for the Drive file resource, review_document prompt and file ID completion."""

import base64
from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp import Client
from fastmcp.tools import ToolResult
from mcp.types import BlobResourceContents, ImageContent, TextContent

import gdrive.drive_helpers as drive_helpers
import core.completions as completions
import gdrive.drive_resources as drive_resources
from core.server import server
from core.utils import UserInputError
from gdrive.drive_helpers import (
    complete_drive_file_ids,
    read_drive_file_resource,
    tool_result_text,
)
from tests.helpers import authenticate_with


@pytest.fixture(autouse=True)
def _default_inline_limit(monkeypatch):
    monkeypatch.delenv("WORKSPACE_MCP_STATELESS_INLINE_MAX_BYTES", raising=False)
    monkeypatch.delenv("WORKSPACE_MCP_MAX_FILE_BYTES", raising=False)


def _drive_file(mime_type: str, size: str | None = None) -> Mock:
    service = Mock()
    metadata = {"id": "f1", "mimeType": mime_type, "name": "File"}
    if size is not None:
        metadata["size"] = size
    service.files.return_value.get.return_value.execute.return_value = metadata
    return service


def _serve(monkeypatch, content: bytes) -> AsyncMock:
    download = AsyncMock(return_value=content)
    monkeypatch.setattr(drive_helpers, "download_media_bytes", download)
    return download


@pytest.mark.asyncio
async def test_google_doc_is_exported_as_plain_text(monkeypatch):
    service = _drive_file("application/vnd.google-apps.document")
    download = _serve(monkeypatch, "Olá".encode())

    result = await read_drive_file_resource(service, "f1")

    service.files.return_value.export_media.assert_called_once_with(
        fileId="f1", mimeType="text/plain"
    )
    assert [(c.content, c.mime_type) for c in result.contents] == [
        ("Olá", "text/plain")
    ]
    assert download.call_args.kwargs["max_bytes"] == 10 * 1024 * 1024


@pytest.mark.asyncio
async def test_google_sheet_is_exported_as_csv(monkeypatch):
    service = _drive_file("application/vnd.google-apps.spreadsheet")
    _serve(monkeypatch, b"a,b\n1,2\n")

    result = await read_drive_file_resource(service, "f1")

    assert result.contents[0].mime_type == "text/csv"
    assert result.contents[0].content == "a,b\n1,2\n"


@pytest.mark.asyncio
async def test_binary_file_is_a_blob_with_its_own_mime_type(monkeypatch):
    service = _drive_file("application/pdf", size="4")
    _serve(monkeypatch, b"%PDF")

    result = await read_drive_file_resource(service, "f1")

    service.files.return_value.get_media.assert_called_once_with(
        fileId="f1", supportsAllDrives=True
    )
    assert [(c.content, c.mime_type) for c in result.contents] == [
        (b"%PDF", "application/pdf")
    ]


@pytest.mark.asyncio
async def test_text_file_that_is_not_utf8_is_a_blob(monkeypatch):
    service = _drive_file("text/plain")
    _serve(monkeypatch, b"\xff\xfe")

    result = await read_drive_file_resource(service, "f1")

    assert result.contents[0].content == b"\xff\xfe"
    assert result.contents[0].mime_type == "text/plain"


@pytest.mark.asyncio
async def test_folder_has_no_content(monkeypatch):
    service = _drive_file("application/vnd.google-apps.folder")
    download = _serve(monkeypatch, b"")

    with pytest.raises(UserInputError, match="no file content"):
        await read_drive_file_resource(service, "f1")
    download.assert_not_awaited()


@pytest.mark.asyncio
async def test_file_over_the_inline_limit_is_refused_before_download(monkeypatch):
    monkeypatch.setenv("WORKSPACE_MCP_STATELESS_INLINE_MAX_BYTES", "10")
    service = _drive_file("application/zip", size="11")
    download = _serve(monkeypatch, b"")

    with pytest.raises(UserInputError, match="over the 10-byte limit"):
        await read_drive_file_resource(service, "f1")
    download.assert_not_awaited()


@pytest.mark.asyncio
async def test_file_id_completion_searches_names_safely():
    service = Mock()
    files_list = service.files.return_value.list
    files_list.return_value.execute.return_value = {"files": [{"id": "a"}]}

    assert await complete_drive_file_ids(service, "Bob's", 20) == ["a"]
    assert "name contains 'Bob\\'s'" in files_list.call_args.kwargs["q"]
    assert files_list.call_args.kwargs["pageSize"] == 20

    await complete_drive_file_ids(service, "", 20)
    assert "name contains" not in files_list.call_args.kwargs["q"]


def test_tool_result_text_keeps_only_text_blocks():
    image = ImageContent(type="image", data="", mimeType="image/png")
    result = ToolResult(content=[TextContent(type="text", text="header"), image])

    assert tool_result_text("plain") == "plain"
    assert tool_result_text(result) == "header"


@pytest.mark.asyncio
async def test_review_document_embeds_the_file_text(monkeypatch):
    get_content = AsyncMock(return_value="--- CONTENT ---\nDraft")
    monkeypatch.setattr(drive_resources, "get_drive_file_content", get_content)

    prompt = await drive_resources.review_document("f1", focus="tone")

    get_content.assert_awaited_once_with(file_id="f1", full_content=False)
    assert "focusing on tone" in prompt
    assert prompt.endswith("--- CONTENT ---\nDraft")


@pytest.mark.asyncio
async def test_resource_read_through_the_server_returns_a_blob(monkeypatch):
    authenticate_with(monkeypatch, _drive_file("image/png", size="3"))
    _serve(monkeypatch, b"PNG")

    async with Client(server) as client:
        templates = await client.list_resource_templates()
        (content,) = await client.read_resource("gdrive://files/f1")

    assert "gdrive://files/{file_id}" in {t.uri_template for t in templates}
    assert isinstance(content, BlobResourceContents)
    assert content.mime_type == "image/png"
    assert base64.b64decode(content.blob) == b"PNG"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ref",
    [
        {"type": "ref/resource", "uri": "gdrive://files/{file_id}"},
        {"type": "ref/prompt", "name": "review_document"},
    ],
)
async def test_file_id_completion_stops_when_backing_tool_is_filtered(monkeypatch, ref):
    service = Mock()
    files_list = service.files.return_value.list
    files_list.return_value.execute.return_value = {"files": [{"id": "a"}]}
    authenticate_with(monkeypatch, service)
    monkeypatch.setattr(completions.auth_info_middleware, "authenticate", AsyncMock())
    argument = {"name": "file_id", "value": ""}

    async with Client(server) as client:
        assert (await client.complete(ref, argument)).values == ["a"]

    components = server.local_provider._components
    tool_key = next(
        k for k in components if k.startswith("tool:get_drive_file_content@")
    )
    monkeypatch.delitem(components, tool_key)
    files_list.reset_mock()

    async with Client(server) as client:
        assert (await client.complete(ref, argument)).values == []
    files_list.assert_not_called()
