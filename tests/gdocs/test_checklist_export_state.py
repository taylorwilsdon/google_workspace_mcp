"""get_doc_as_markdown takes native checkbox state from the Drive markdown export."""

from unittest.mock import AsyncMock, Mock

import pytest

from gdocs import docs_tools
from tests.gdocs.test_docs_markdown import CHECKLIST_DOC, LIST_DOC
from tests.gdocs.test_suggestions_view_mode import _unwrap


async def _read(doc, monkeypatch, download):
    monkeypatch.setattr(docs_tools, "download_media_bytes", download)
    docs_service = Mock()
    docs_service.documents.return_value.get.return_value.execute.return_value = doc
    drive_service = Mock()
    result = await _unwrap(docs_tools.get_doc_as_markdown)(
        drive_service=drive_service,
        docs_service=docs_service,
        user_google_email="user@example.com",
        document_id="doc123",
        include_comments=False,
    )
    return result, drive_service


@pytest.mark.asyncio
async def test_checked_item_without_strikethrough_renders_checked(monkeypatch):
    download = AsyncMock(return_value=b"- [x] Buy groceries\n- [x] ~~Walk the dog~~\n")

    result, drive_service = await _read(CHECKLIST_DOC, monkeypatch, download)

    assert "- [x] Buy groceries" in result
    assert "- [x] Walk the dog" in result
    drive_service.files.return_value.export_media.assert_called_once_with(
        fileId="doc123", mimeType="text/markdown"
    )


@pytest.mark.asyncio
async def test_failed_export_falls_back_to_strikethrough(monkeypatch):
    download = AsyncMock(side_effect=RuntimeError("export too large"))

    result, _ = await _read(CHECKLIST_DOC, monkeypatch, download)

    assert "- [ ] Buy groceries" in result
    assert "- [x] Walk the dog" in result


@pytest.mark.asyncio
async def test_doc_without_checklist_is_not_exported(monkeypatch):
    download = AsyncMock()

    await _read(LIST_DOC, monkeypatch, download)

    download.assert_not_called()
