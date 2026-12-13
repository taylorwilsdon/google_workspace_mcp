"""Tests that get_drive_file_download_url streams to disk instead of buffering.

Buffering the payload in memory made peak RSS a multiple of the file size, which
took whole machines down on multi-gigabyte downloads (#994). These tests pin the
streaming contract: the download handle is a real file, the temp file is always
cleaned up, and nothing base64-encodes the payload on the way to storage.
"""

import asyncio
import base64
import io
import os
import time
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastmcp.tools import ToolResult
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse

import core.attachment_storage as attachment_storage
from core.attachment_storage import AttachmentStorage
from core.server import serve_attachment
from gdrive.drive_helpers import _download_file_to_temp
from gdrive.drive_tools import get_drive_file_download_url


def _unwrap(tool):
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _attachment_request(file_id):
    scope = {
        "type": "http",
        "method": "GET",
        "path": f"/attachments/{file_id}",
        "headers": [],
        "query_string": b"",
        "path_params": {"file_id": file_id},
    }
    return Request(scope)


class _FakeDownloader:
    """Stand-in for MediaIoBaseDownload that records the handle it was given."""

    handles = []

    def __init__(self, fh, request, chunksize=None):
        type(self).handles.append(fh)
        self._fh = fh
        self._data = _FakeDownloader.data

    def next_chunk(self):
        self._fh.write(self._data)
        return None, True


def _patch_downloader(content_bytes):
    _FakeDownloader.data = content_bytes
    _FakeDownloader.handles = []
    return patch("gdrive.drive_helpers.MediaIoBaseDownload", _FakeDownloader)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    """Point attachment storage at a scratch directory."""
    storage_dir = tmp_path / "attachments"
    monkeypatch.setattr(attachment_storage, "STORAGE_DIR", storage_dir)
    instance = AttachmentStorage()
    monkeypatch.setattr(attachment_storage, "get_attachment_storage", lambda: instance)
    monkeypatch.setattr("gdrive.drive_tools.get_attachment_storage", lambda: instance)
    return instance


@pytest.fixture
def mock_resolve():
    with patch("gdrive.drive_tools.resolve_drive_item") as m:
        m.return_value = (
            "file123",
            {
                "name": "clip.mp4",
                "mimeType": "video/mp4",
                "webViewLink": "https://drive.google.com/file/file123",
            },
        )
        yield m


@pytest.mark.asyncio
async def test_download_to_temp_writes_to_a_real_file():
    mock_service = Mock()
    mock_service.files().get_media.return_value = "req"

    with _patch_downloader(b"payload"):
        tmp_path = await _download_file_to_temp(mock_service, "file123")

    try:
        assert tmp_path.read_bytes() == b"payload"
        # The whole point: the download target must not be an in-memory buffer.
        assert not isinstance(_FakeDownloader.handles[0], io.BytesIO)
    finally:
        tmp_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_download_to_temp_removes_temp_file_on_failure():
    mock_service = Mock()
    mock_service.files().get_media.return_value = "req"

    class _Boom(_FakeDownloader):
        def next_chunk(self):
            raise RuntimeError("network died")

    with patch("gdrive.drive_helpers.MediaIoBaseDownload", _Boom):
        _FakeDownloader.handles = []
        with pytest.raises(RuntimeError):
            await _download_file_to_temp(mock_service, "file123")

    assert not Path(_Boom.handles[0].name).exists()


@pytest.mark.asyncio
async def test_download_url_moves_payload_into_storage(mock_resolve, storage):
    mock_service = Mock()
    mock_service.files().get_media.return_value = "req"

    with (
        _patch_downloader(b"video-bytes"),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=False),
        patch("gdrive.drive_tools.get_transport_mode", return_value="stdio"),
    ):
        result = await _unwrap(get_drive_file_download_url)(
            service=mock_service,
            user_google_email="user@example.com",
            file_id="file123",
        )

    saved = Path(result.split("📎 Saved to: ")[1].splitlines()[0].strip())
    assert saved.read_bytes() == b"video-bytes"
    assert "11 bytes" in result
    # The temp file was moved, not copied, so nothing is left behind.
    assert not Path(_FakeDownloader.handles[0].name).exists()


@pytest.mark.asyncio
async def test_download_url_save_failure_marks_span_as_degraded(
    mock_resolve, storage, monkeypatch
):
    error = OSError(30, "Read-only file system")
    monkeypatch.setattr(storage, "save_attachment_from_path", Mock(side_effect=error))
    record = Mock()
    monkeypatch.setattr("gdrive.drive_tools.record_degraded_failure", record)

    with (
        _patch_downloader(b"video-bytes"),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=False),
    ):
        result = await _unwrap(get_drive_file_download_url)(
            service=Mock(),
            user_google_email="user@example.com",
            file_id="file123",
        )

    assert result.startswith("Error: Failed to save file for download.")
    record.assert_called_once_with(error)


@pytest.mark.asyncio
async def test_worker_save_survives_concurrent_attachment_route_sweep(
    mock_resolve, tmp_path, monkeypatch
):
    storage_dir = tmp_path / "attachments"
    source = tmp_path / "stale-download.tmp"
    source.write_bytes(b"video-bytes")
    past = time.time() - 7200
    os.utime(source, (past, past))

    async def stale_download(*_args, **_kwargs):
        return source

    monkeypatch.setattr(attachment_storage, "STORAGE_DIR", storage_dir)
    monkeypatch.setattr(attachment_storage, "_attachment_storage", None)
    attachment_id = "00000000-0000-0000-0000-000000000001"
    monkeypatch.setattr(attachment_storage.uuid, "uuid4", lambda: attachment_id)
    monkeypatch.setattr("gdrive.drive_tools._download_file_to_temp", stale_download)
    storage = attachment_storage.get_attachment_storage()

    moved = Event()
    resume_save = Event()
    real_move = attachment_storage.shutil.move

    def pause_after_move(src, dst):
        result = real_move(src, dst)
        moved.set()
        if not resume_save.wait(timeout=5):
            raise TimeoutError("attachment route did not run")
        return result

    monkeypatch.setattr(attachment_storage.shutil, "move", pause_after_move)

    with (
        patch("gdrive.drive_tools.is_stateless_mode", return_value=False),
        patch("gdrive.drive_tools.get_transport_mode", return_value="stdio"),
    ):
        download = asyncio.create_task(
            _unwrap(get_drive_file_download_url)(
                service=Mock(),
                user_google_email="user@example.com",
                file_id="file123",
            )
        )
        move_completed = await asyncio.to_thread(moved.wait, 5)
        if not move_completed:
            resume_save.set()
            await download
        assert move_completed

        try:
            racing_response = await serve_attachment(_attachment_request(attachment_id))
        finally:
            resume_save.set()
        result = await download

    assert isinstance(racing_response, JSONResponse)
    assert racing_response.status_code == 404
    assert "Saved to:" in result
    assert not source.exists()

    saved_path = Path(storage._metadata[attachment_id]["file_path"])
    assert saved_path.read_bytes() == b"video-bytes"
    assert isinstance(
        await serve_attachment(_attachment_request(attachment_id)), FileResponse
    )


@pytest.mark.asyncio
async def test_download_url_stateless_mode_returns_whole_file_and_cleans_up(
    mock_resolve, monkeypatch
):
    monkeypatch.delenv("WORKSPACE_MCP_STATELESS_INLINE_MAX_BYTES", raising=False)
    monkeypatch.delenv("WORKSPACE_MCP_MAX_FILE_BYTES", raising=False)
    mock_service = Mock()
    mock_service.files().get_media.return_value = "req"
    payload = bytes(range(256)) * 2  # 512 bytes, binary-safe

    with (
        _patch_downloader(payload),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=True),
    ):
        result = await _unwrap(get_drive_file_download_url)(
            service=mock_service,
            user_google_email="user@example.com",
            file_id="file123",
        )

    assert isinstance(result, ToolResult)
    text, resource = result.content
    assert "512 bytes" in text.text
    assert resource.type == "resource"
    assert resource.resource.mime_type == "video/mp4"
    assert base64.b64decode(resource.resource.blob) == payload
    assert result.structured_content == {"result": text.text}
    assert not Path(_FakeDownloader.handles[0].name).exists()


@pytest.mark.asyncio
async def test_download_url_stateless_mode_refuses_oversize_and_cleans_up(
    mock_resolve, monkeypatch
):
    monkeypatch.setenv("WORKSPACE_MCP_STATELESS_INLINE_MAX_BYTES", "100")
    mock_service = Mock()
    mock_service.files().get_media.return_value = "req"

    with (
        _patch_downloader(b"x" * 500),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=True),
    ):
        result = await _unwrap(get_drive_file_download_url)(
            service=mock_service,
            user_google_email="user@example.com",
            file_id="file123",
        )

    assert isinstance(result, str)
    assert "500 bytes" in result
    assert "exceeds the inline limit" in result
    assert not Path(_FakeDownloader.handles[0].name).exists()


@pytest.mark.asyncio
async def test_download_url_stateless_mode_refuses_declared_oversize_before_download(
    mock_resolve, monkeypatch
):
    monkeypatch.setenv("WORKSPACE_MCP_STATELESS_INLINE_MAX_BYTES", "100")
    mock_resolve.return_value[1]["size"] = "500"
    mock_service = Mock()

    with (
        _patch_downloader(b"x" * 500),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=True),
    ):
        result = await _unwrap(get_drive_file_download_url)(
            service=mock_service,
            user_google_email="user@example.com",
            file_id="file123",
        )

    assert "500 bytes" in result
    assert "exceeds the inline limit of 100 bytes" in result
    assert _FakeDownloader.handles == []
    mock_service.files().get_media.assert_not_called()


@pytest.mark.asyncio
async def test_download_url_stateless_mode_zero_limit_skips_download(
    mock_resolve, monkeypatch
):
    """A zero limit disables inlining, even for an empty file."""
    monkeypatch.setenv("WORKSPACE_MCP_STATELESS_INLINE_MAX_BYTES", "0")
    mock_service = Mock()

    with (
        _patch_downloader(b""),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=True),
    ):
        result = await _unwrap(get_drive_file_download_url)(
            service=mock_service,
            user_google_email="user@example.com",
            file_id="file123",
        )

    assert isinstance(result, str)
    assert "inline returns are disabled" in result
    assert _FakeDownloader.handles == []
    mock_service.files().get_media.assert_not_called()


@pytest.mark.asyncio
async def test_download_url_stateless_mode_ignores_declared_size_of_exports(
    mock_resolve, monkeypatch
):
    """A Workspace file's declared size is its storage size, not its export's."""
    monkeypatch.setenv("WORKSPACE_MCP_STATELESS_INLINE_MAX_BYTES", "100")
    mock_resolve.return_value = (
        "doc123",
        {
            "name": "Notes",
            "mimeType": "application/vnd.google-apps.document",
            "webViewLink": "https://docs.google.com/document/d/doc123",
            "size": "500",
        },
    )
    mock_service = Mock()
    mock_service.files().export_media.return_value = "req"

    with (
        _patch_downloader(b"%PDF-1.7"),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=True),
    ):
        result = await _unwrap(get_drive_file_download_url)(
            service=mock_service,
            user_google_email="user@example.com",
            file_id="doc123",
        )

    text, resource = result.content
    assert "exported to application/pdf" in text.text
    assert resource.resource.uri == "gdrive://doc123/Notes.pdf"
    assert base64.b64decode(resource.resource.blob) == b"%PDF-1.7"


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stdio", "streamable-http"])
async def test_download_url_return_base64_includes_standard_base64(
    mock_resolve: Mock, storage: AttachmentStorage, transport: str
) -> None:
    mock_service = Mock()
    mock_service.files().get_media.return_value = "req"
    payload = b"\xfb\xff video-bytes"

    with (
        _patch_downloader(payload),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=False),
        patch("gdrive.drive_tools.get_transport_mode", return_value=transport),
        patch(
            "gdrive.drive_tools.get_attachment_url",
            return_value="http://localhost:8000/attachments/x",
        ),
    ):
        result = await _unwrap(get_drive_file_download_url)(
            service=mock_service,
            user_google_email="user@example.com",
            file_id="file123",
            return_base64=True,
        )

    encoded = base64.b64encode(payload).decode("ascii")
    assert "standard base64" in result
    assert result.rstrip().endswith(encoded)
    assert base64.b64decode(result.rstrip().splitlines()[-1]) == payload


@pytest.mark.asyncio
@pytest.mark.parametrize("limit, inlined", [("11", True), ("10", False)])
async def test_download_url_return_base64_respects_inline_limit(
    mock_resolve: Mock,
    storage: AttachmentStorage,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    inlined: bool,
) -> None:
    monkeypatch.setenv("WORKSPACE_MCP_STATELESS_INLINE_MAX_BYTES", limit)
    mock_service = Mock()
    mock_service.files().get_media.return_value = "req"

    with (
        _patch_downloader(b"video-bytes"),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=False),
        patch("gdrive.drive_tools.get_transport_mode", return_value="stdio"),
    ):
        result = await _unwrap(get_drive_file_download_url)(
            service=mock_service,
            user_google_email="user@example.com",
            file_id="file123",
            return_base64=True,
        )

    assert "Saved to:" in result
    assert ("standard base64" in result) is inlined
    assert (
        "Base64 content omitted: 11 bytes is over the 10-byte" in result
    ) is not inlined


@pytest.mark.asyncio
async def test_download_url_omits_base64_by_default(
    mock_resolve: Mock, storage: AttachmentStorage
) -> None:
    mock_service = Mock()
    mock_service.files().get_media.return_value = "req"

    with (
        _patch_downloader(b"video-bytes"),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=False),
        patch("gdrive.drive_tools.get_transport_mode", return_value="stdio"),
    ):
        result = await _unwrap(get_drive_file_download_url)(
            service=mock_service,
            user_google_email="user@example.com",
            file_id="file123",
        )

    assert "standard base64" not in result


@pytest.mark.asyncio
async def test_download_url_return_base64_removes_temp_file_on_cancel(
    mock_resolve: Mock, storage: AttachmentStorage, tmp_path: Path
) -> None:
    downloaded = tmp_path / "download.bin"
    downloaded.write_bytes(b"video-bytes")

    with (
        patch(
            "gdrive.drive_tools._download_file_to_temp",
            new=AsyncMock(return_value=downloaded),
        ),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=False),
        patch(
            "gdrive.drive_tools.base64_block_for_file",
            side_effect=asyncio.CancelledError,
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            await _unwrap(get_drive_file_download_url)(
                service=Mock(),
                user_google_email="user@example.com",
                file_id="file123",
                return_base64=True,
            )

    assert not downloaded.exists()


@pytest.mark.asyncio
async def test_download_url_return_base64_skipped_in_stateless_mode(
    mock_resolve: Mock,
) -> None:
    mock_service = Mock()
    mock_service.files().get_media.return_value = "req"

    with (
        _patch_downloader(b"video-bytes"),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=True),
    ):
        result = await _unwrap(get_drive_file_download_url)(
            service=mock_service,
            user_google_email="user@example.com",
            file_id="file123",
            return_base64=True,
        )

    text, resource = result.content
    assert "standard base64" not in text.text
    assert base64.b64decode(resource.resource.blob) == b"video-bytes"
