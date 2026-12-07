"""Tests that get_drive_file_download_url keeps the full title of exported files.

Google-native files have no extension in their name, so a dot in the title is
part of the title and must survive the export (as it does for Drawings).
"""

import base64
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


def _unwrap(tool):
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


class _FakeDownloader:
    def __init__(self, fh, request, chunksize=None):
        self._fh = fh

    def next_chunk(self):
        self._fh.write(b"exported-bytes")
        return None, True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "google_mime, name, export_format, mime_type, filename",
    [
        (DOC, "Plan.v1.2", None, PDF, "Plan.v1.2.pdf"),
        (DOC, "Plan.v1.2", "docx", DOCX, "Plan.v1.2.docx"),
        (SHEET, "Prices.2026", None, XLSX, "Prices.2026.xlsx"),
        (SHEET, "Prices.2026", "csv", "text/csv", "Prices.2026.csv"),
        (SHEET, "Prices.2026", "pdf", PDF, "Prices.2026.pdf"),
        (SLIDES, "Deck.v2", None, PDF, "Deck.v2.pdf"),
        (SLIDES, "Deck.v2", "pptx", PPTX, "Deck.v2.pptx"),
        (DOC, "Notes.pdf", "pdf", PDF, "Notes.pdf"),
    ],
)
async def test_download_url_keeps_dotted_title(
    google_mime, name, export_format, mime_type, filename
):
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
    assert resource.resource.uri == f"gdrive://file123/{filename}"
    assert base64.b64decode(resource.resource.blob) == b"exported-bytes"
