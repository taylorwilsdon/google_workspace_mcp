"""batch_update_doc must send section and header/footer operations to their tab_id."""

from typing import Any
from unittest.mock import Mock

import pytest

from gdocs import docs_tools


def _unwrap(tool: Any) -> Any:
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _tab(tab_id: str, style: dict[str, str], section_break: int) -> dict[str, Any]:
    return {
        "tabProperties": {"tabId": tab_id},
        "documentTab": {
            "documentStyle": style,
            "body": {
                "content": [
                    {"endIndex": 1, "sectionBreak": {"sectionStyle": {}}},
                    {
                        "startIndex": section_break,
                        "endIndex": section_break + 1,
                        "sectionBreak": {"sectionStyle": {}},
                    },
                ]
            },
        },
    }


@pytest.fixture()
def service() -> Mock:
    """A document whose first tab has a header and whose nested tab has a footer."""
    first = _tab("t.first", {"defaultHeaderId": "kix.h1"}, 25)
    first["childTabs"] = [_tab("t.child", {"defaultFooterId": "kix.f2"}, 40)]
    first_tab = first["documentTab"]

    def get(**kwargs: Any) -> Mock:
        # Without includeTabsContent the API returns only the first tab's content.
        doc = {"tabs": [first]} if kwargs.get("includeTabsContent") else first_tab
        return Mock(execute=Mock(return_value=doc))

    mock = Mock()
    mock.documents.return_value.get.side_effect = get
    mock.documents.return_value.batchUpdate.return_value.execute.return_value = {
        "replies": [{}]
    }
    return mock


async def _run(service: Mock, *operations: dict[str, Any]) -> tuple[str, Any]:
    result = await _unwrap(docs_tools.batch_update_doc)(
        service=service,
        user_google_email="user@example.com",
        document_id="d" * 25,
        operations=list(operations),
    )
    call = service.documents.return_value.batchUpdate.call_args
    return result, call and call.kwargs["body"]["requests"][0]


@pytest.mark.asyncio
async def test_update_section_style_targets_tab(service: Mock) -> None:
    operation = {
        "type": "update_section_style",
        "start_index": 1,
        "end_index": 20,
        "margin_left": 72,
        "tab_id": "t.child",
    }
    _, request = await _run(service, operation)

    assert request["updateSectionStyle"]["range"] == {
        "startIndex": 1,
        "endIndex": 20,
        "tabId": "t.child",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("section_break_index", "expected_index"), [(None, 0), (0, 0), (40, 40)]
)
async def test_create_header_targets_tab(
    service: Mock, section_break_index: int | None, expected_index: int
) -> None:
    operation: dict[str, Any] = {
        "type": "create_header_footer",
        "section_type": "header",
        "tab_id": "t.child",
    }
    if section_break_index is not None:
        operation["section_break_index"] = section_break_index
    result, request = await _run(service, operation)

    assert "Successfully executed 1 operations" in result
    assert request["createHeader"]["sectionBreakLocation"] == {
        "index": expected_index,
        "tabId": "t.child",
    }


@pytest.mark.asyncio
async def test_create_footer_checks_the_target_tab_for_an_existing_one(
    service: Mock,
) -> None:
    operation = {"type": "create_header_footer", "section_type": "footer"}
    result, request = await _run(service, {**operation, "tab_id": "t.child"})
    assert "already exists" in result
    assert request is None

    _, request = await _run(service, operation)
    assert request == {"createFooter": {"type": "DEFAULT"}}


@pytest.mark.asyncio
async def test_each_operation_is_checked_against_its_own_tab(service: Mock) -> None:
    footer = {"type": "create_header_footer", "section_type": "footer"}
    header = {"type": "create_header_footer", "section_type": "header"}

    # The first tab has no footer, but the second operation names a tab that has one.
    result, request = await _run(service, footer, {**footer, "tab_id": "t.child"})
    assert "already exists" in result
    assert request is None

    # Without tab_id the header is checked against the first tab, which has one.
    result, request = await _run(service, {**header, "tab_id": "t.child"}, header)
    assert "already exists" in result
    assert request is None


@pytest.mark.asyncio
async def test_create_header_reports_an_unknown_tab(service: Mock) -> None:
    operation = {
        "type": "create_header_footer",
        "section_type": "header",
        "tab_id": "t.missing",
    }
    result, request = await _run(service, operation)

    assert "Tab 't.missing' not found" in result
    assert request is None
