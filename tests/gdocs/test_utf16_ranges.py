"""Google Docs write helpers measure text ranges in UTF-16 code units."""

from typing import Any
from unittest.mock import Mock

import pytest

from gdocs import docs_tools
from gdocs.docs_helpers import utf16_length
from gdocs.managers.table_operation_manager import TableOperationManager

DOC_ID = "1" * 24


def _unwrap(tool: Any) -> Any:
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _mock_docs_service() -> tuple[Mock, list[dict[str, Any]]]:
    service = Mock()
    captured: list[dict[str, Any]] = []

    def _batch_update(documentId: str, body: dict[str, Any]) -> Mock:
        captured.append(body)
        req = Mock()
        req.execute.return_value = {"replies": []}
        return req

    service.documents.return_value.batchUpdate.side_effect = _batch_update
    return service, captured


def test_utf16_length_counts_non_bmp_and_lone_surrogate() -> None:
    assert utf16_length("abc") == 3
    assert utf16_length("Launch 🚀") == 9
    assert utf16_length("\ud800") == 1


@pytest.mark.asyncio
async def test_modify_doc_text_replace_at_start_uses_utf16() -> None:
    service, captured = _mock_docs_service()
    modify_doc_text = _unwrap(docs_tools.modify_doc_text)

    # "Launch 🚀" has len=8 but utf16_length=9.
    await modify_doc_text(
        service=service,
        user_google_email="user@example.com",
        document_id=DOC_ID,
        start_index=0,
        end_index=6,
        text="Launch 🚀",
        bold=True,
    )

    requests = captured[0]["requests"]
    assert requests[0]["insertText"] == {
        "location": {"index": 1},
        "text": "Launch 🚀",
    }
    assert requests[1]["deleteContentRange"]["range"] == {
        "startIndex": 10,
        "endIndex": 15,
    }
    assert requests[2]["updateTextStyle"]["range"] == {
        "startIndex": 1,
        "endIndex": 10,
    }


@pytest.mark.asyncio
async def test_modify_doc_text_replace_at_start_ascii_formats_full_text() -> None:
    service, captured = _mock_docs_service()
    modify_doc_text = _unwrap(docs_tools.modify_doc_text)

    await modify_doc_text(
        service=service,
        user_google_email="user@example.com",
        document_id=DOC_ID,
        start_index=0,
        end_index=5,
        text="Hi",
        bold=True,
    )

    requests = captured[0]["requests"]
    assert requests[0]["insertText"] == {"location": {"index": 1}, "text": "Hi"}
    assert requests[1]["deleteContentRange"]["range"] == {
        "startIndex": 3,
        "endIndex": 7,
    }
    assert requests[2]["updateTextStyle"]["range"] == {
        "startIndex": 1,
        "endIndex": 3,
    }


@pytest.mark.asyncio
async def test_modify_doc_text_replace_nonzero_uses_utf16_for_format() -> None:
    service, captured = _mock_docs_service()
    modify_doc_text = _unwrap(docs_tools.modify_doc_text)

    await modify_doc_text(
        service=service,
        user_google_email="user@example.com",
        document_id=DOC_ID,
        start_index=5,
        end_index=10,
        text="🚀 Go 🎉",
        bold=True,
    )

    requests = captured[0]["requests"]
    # "🚀 Go 🎉" has len=6, utf16_length=8 -> [5, 13)
    assert requests[2]["updateTextStyle"]["range"] == {
        "startIndex": 5,
        "endIndex": 13,
    }


@pytest.mark.asyncio
async def test_modify_doc_text_replace_in_segment_at_zero_uses_utf16() -> None:
    service, captured = _mock_docs_service()
    modify_doc_text = _unwrap(docs_tools.modify_doc_text)

    # In a header/footer segment, index 0 is valid and is not shifted to 1.
    await modify_doc_text(
        service=service,
        user_google_email="user@example.com",
        document_id=DOC_ID,
        start_index=0,
        end_index=4,
        text="Note 🚀",
        bold=True,
        segment_id="kix.header1",
    )

    requests = captured[0]["requests"]
    assert requests[1]["insertText"] == {
        "location": {"index": 0, "segmentId": "kix.header1"},
        "text": "Note 🚀",
    }
    assert requests[2]["updateTextStyle"]["range"] == {
        "startIndex": 0,
        "endIndex": 7,
        "segmentId": "kix.header1",
    }


@pytest.mark.asyncio
async def test_insert_doc_elements_list_is_flat_with_utf16_range() -> None:
    service, captured = _mock_docs_service()
    insert_doc_elements = _unwrap(docs_tools.insert_doc_elements)

    # "🚀 First\n🎉" has len=9, utf16_length=11 -> [5, 16)
    await insert_doc_elements(
        service=service,
        user_google_email="user@example.com",
        document_id=DOC_ID,
        element_type="list",
        index=5,
        list_type="UNORDERED",
        text="🚀 First\n🎉",
    )

    requests = captured[0]["requests"]
    assert all(isinstance(req, dict) for req in requests)
    assert requests[1]["createParagraphBullets"]["range"] == {
        "startIndex": 5,
        "endIndex": 16,
    }


@pytest.mark.asyncio
async def test_table_operation_manager_uses_utf16_header_bold_range() -> None:
    service, captured = _mock_docs_service()
    manager = TableOperationManager(service)
    table = {
        "start_index": 2,
        "cells": [
            [
                {
                    "start_index": 4,
                    "end_index": 6,
                    "insertion_index": 5,
                    "content": "\n",
                }
            ]
        ],
    }

    count = await manager._populate_table_cells_batch(
        document_id=DOC_ID,
        table=table,
        table_data=[["Status 🚀"]],
        bold_headers=True,
        header_rows=0,
    )

    assert count == 1
    requests = captured[0]["requests"]
    style_req = next(req for req in requests if "updateTextStyle" in req)
    # "Status 🚀" has len=8, utf16_length=9 -> [5, 14)
    assert style_req["updateTextStyle"]["range"] == {
        "startIndex": 5,
        "endIndex": 14,
    }
