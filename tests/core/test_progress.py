"""MCP progress notifications from core.context and Drive/Gmail downloads."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastmcp import Client, FastMCP

import core.file_limits as file_limits
import gdrive.drive_tools  # noqa: F401
from core.context import report_progress
from core.server import server as core_server
from tests.helpers import authenticate_with


@pytest.mark.asyncio
async def test_progress_is_a_no_op_outside_a_request():
    await report_progress(1, 2, "half")


@pytest.mark.asyncio
async def test_progress_reaches_the_client_during_a_request():
    server = FastMCP(name="test")

    @server.tool
    async def slow() -> str:
        await report_progress(1, 2)
        return "done"

    progress = []

    async def on_progress(value, total, message):
        progress.append((value, total))

    async with Client(server, progress_handler=on_progress) as client:
        await client.call_tool("slow", {})

    assert progress == [(1, 2)]


@pytest.mark.asyncio
async def test_download_progress_is_reported_once_per_mebibyte(monkeypatch):
    reported = []

    async def record(progress, total=None, message=None):
        reported.append((progress, total))

    monkeypatch.setattr(file_limits, "report_progress", record)
    mib = 1024 * 1024
    received = 0
    for size in (mib // 2, mib + mib // 2, mib + mib // 2 + 10, 2 * mib + 1):
        await file_limits.report_download_progress(received, size, 3 * mib)
        received = size

    assert reported == [(mib + mib // 2, 3 * mib), (2 * mib + 1, 3 * mib)]


@pytest.mark.asyncio
async def test_progress_never_goes_back_within_a_request():
    """A retried download restarts at 0; MCP requires increasing progress."""
    server = FastMCP(name="test")
    mib = 1024 * 1024

    @server.tool
    async def download_twice() -> str:
        for _attempt in range(2):
            received = 0
            for size in (mib, 2 * mib):
                await file_limits.report_download_progress(received, size, 2 * mib)
                received = size
        await file_limits.report_download_progress(0, 3 * mib)
        return "done"

    progress = []

    async def on_progress(value, total, message):
        progress.append(value)

    async with Client(server, progress_handler=on_progress) as client:
        await client.call_tool("download_twice", {})

    assert progress == [mib, 2 * mib, 3 * mib]


class _FakeDownloader:
    """MediaIoBaseDownload stand-in serving three 1 MiB chunks."""

    CHUNK = 1024 * 1024
    TOTAL = 3 * CHUNK

    def __init__(self, fh, _request, chunksize):
        self.fh = fh
        self.received = 0

    def next_chunk(self):
        self.fh.write(b"a" * self.CHUNK)
        self.received += self.CHUNK
        status = SimpleNamespace(
            resumable_progress=self.received, total_size=self.TOTAL
        )
        return status, self.received == self.TOTAL


@pytest.mark.asyncio
async def test_drive_file_download_reports_progress_through_the_server(monkeypatch):
    monkeypatch.delenv("WORKSPACE_MCP_MAX_FILE_BYTES", raising=False)
    monkeypatch.setattr(file_limits, "MediaIoBaseDownload", _FakeDownloader)
    service = Mock()
    service.files.return_value.get.return_value.execute.return_value = {
        "id": "f1",
        "mimeType": "text/plain",
        "name": "big.txt",
    }
    authenticate_with(monkeypatch, service)
    progress = []

    async def on_progress(value, total, message):
        progress.append((value, total))

    async with Client(core_server, progress_handler=on_progress) as client:
        await client.call_tool(
            "get_drive_file_content",
            {"file_id": "f1", "user_google_email": "user@example.com"},
        )

    mib = _FakeDownloader.CHUNK
    assert progress == [(mib, 3 * mib), (2 * mib, 3 * mib), (3 * mib, 3 * mib)]
