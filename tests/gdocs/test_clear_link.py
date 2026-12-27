"""clear_link must work as the only formatting parameter."""

from typing import Any
from unittest.mock import Mock

import pytest

from gdocs import docs_tools

DOC_ID = "d" * 25
CLEAR_LINK_REQUEST = {
    "updateTextStyle": {
        "range": {"startIndex": 5, "endIndex": 9},
        "textStyle": {},
        "fields": "link",
    }
}


def _unwrap(tool: Any) -> Any:
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


@pytest.fixture()
def service() -> Mock:
    mock = Mock()
    mock.documents.return_value.batchUpdate.return_value.execute.return_value = {
        "replies": [{}]
    }
    return mock


def _sent_requests(service: Mock) -> list[Any]:
    return service.documents.return_value.batchUpdate.call_args.kwargs["body"][
        "requests"
    ]


@pytest.mark.asyncio
async def test_batch_update_doc_clears_a_link(service: Mock) -> None:
    result = await _unwrap(docs_tools.batch_update_doc)(
        service=service,
        user_google_email="user@example.com",
        document_id=DOC_ID,
        operations=[
            {
                "type": "format_text",
                "start_index": 5,
                "end_index": 9,
                "clear_link": True,
            }
        ],
    )

    assert "Successfully executed 1 operations" in result
    assert _sent_requests(service) == [CLEAR_LINK_REQUEST]


@pytest.mark.asyncio
async def test_modify_doc_text_clears_a_link(service: Mock) -> None:
    await _unwrap(docs_tools.modify_doc_text)(
        service=service,
        user_google_email="user@example.com",
        document_id=DOC_ID,
        start_index=5,
        end_index=9,
        clear_link=True,
    )

    assert _sent_requests(service) == [CLEAR_LINK_REQUEST]


@pytest.mark.asyncio
async def test_modify_doc_text_treats_clear_link_false_as_omitted(
    service: Mock,
) -> None:
    result = await _unwrap(docs_tools.modify_doc_text)(
        service=service,
        user_google_email="user@example.com",
        document_id=DOC_ID,
        start_index=5,
        text="new",
        clear_link=False,
    )

    assert "Inserted text at index 5" in result
    assert _sent_requests(service) == [
        {"insertText": {"text": "new", "location": {"index": 5}}}
    ]
