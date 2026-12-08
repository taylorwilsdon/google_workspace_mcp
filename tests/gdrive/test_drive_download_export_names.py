"""Tests that get_drive_file_download_url keeps the full title of exported files."""

import base64
from typing import Any, BinaryIO, Callable, Optional
from unittest.mock import Mock, patch

import pytest

from gdrive.drive_tools import get_drive_file_download_url

DOC = "application/vnd.google-apps.document"
SHEET = "application/vnd.google-apps.spreadsheet"
SLIDES = "application/vnd.google-apps.presentation"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
PDF = "application/pdf"


def _unwrap(tool: Any) -> Callable[..., Any]:
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


class _FakeDownloader:
    def __init__(
        self, fh: BinaryIO, request: object, chunksize: Optional[int] = None
    ) -> None:
        self._fh = fh

    def next_chunk(self) -> tuple[None, bool]:
        self._fh.write(b"exported-bytes")
        return None, True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "google_mime, name, export_format, mime_type, uri_name",
    [
        (DOC, "Plan.v1.2", None, PDF, "Plan.v1.2.pdf"),
        (DOC, "Plan.v1.2", "docx", DOCX, "Plan.v1.2.docx"),
        (SHEET, "Prices.2026", None, XLSX, "Prices.2026.xlsx"),
        (SHEET, "Prices.2026", "csv", "text/csv", "Prices.2026.csv"),
        (SHEET, "Prices.2026", "pdf", PDF, "Prices.2026.pdf"),
        (SLIDES, "Deck.v2", None, PDF, "Deck.v2.pdf"),
        (SLIDES, "Deck.v2", "pptx", PPTX, "Deck.v2.pptx"),
        (DOC, "Notes.pdf", "pdf", PDF, "Notes.pdf"),
        (DOC, "Q1/Q2", None, PDF, "Q1%2FQ2.pdf"),
    ],
)
async def test_download_url_keeps_dotted_title(
    google_mime: str,
    name: str,
    export_format: Optional[str],
    mime_type: str,
    uri_name: str,
) -> None:
    mock_service = Mock()
    mock_service.files().export_media.return_value = "req"
    metadata = {
        "name": name,
        "mimeType": google_mime,
        "webViewLink": "https://docs.google.com/d/file123",
    }

    with (
        patch(
            "gdrive.drive_tools.resolve_drive_item",
            return_value=("file123", metadata),
        ),
        patch("gdrive.drive_helpers.MediaIoBaseDownload", _FakeDownloader),
        patch("gdrive.drive_tools.is_stateless_mode", return_value=True),
        patch("gdrive.drive_tools.gcs_files_enabled", return_value=False),
        patch("gdrive.drive_tools.get_stateless_inline_max_bytes", return_value=1024),
    ):
        result = await _unwrap(get_drive_file_download_url)(
            service=mock_service,
            user_google_email="user@example.com",
            file_id="file123",
            export_format=export_format,
        )

    mock_service.files().export_media.assert_called_with(
        fileId="file123", mimeType=mime_type
    )
    _, resource = result.content
    assert resource.resource.uri == f"gdrive://file123/{uri_name}"
    assert base64.b64decode(resource.resource.blob) == b"exported-bytes"
