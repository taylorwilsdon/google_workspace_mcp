"""Tests for standalone update_paragraph_style readback receipts."""

import asyncio
import logging
import threading
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import Mock

import pytest
from google.auth.credentials import AnonymousCredentials

from gdocs import docs_helpers, docs_tools
from gdocs.docs_helpers import (
    create_bullet_list_request,
    format_paragraph_style_receipt,
    get_document_revision,
    read_paragraph_write_receipt,
    receipt_get_kwargs,
    request_receipt_range,
    snapshot_paragraph_range,
)

DOC_ID: str = "a" * 25
URL: str = f"https://docs.google.com/document/d/{DOC_ID}/edit"

PARAGRAPH_FIELDS: str = (
    "paragraph(paragraphStyle(namedStyleType),bullet,elements(textRun(content)))"
)
CONTENT_FIELDS: str = f"content(startIndex,endIndex,{PARAGRAPH_FIELDS})"
BODY_FIELDS: str = f"body({CONTENT_FIELDS})"
DEFAULT_BODY_FIELDS: str = f"revisionId,{BODY_FIELDS}"
FIRST_TAB_SEGMENT_FIELDS: str = "revisionId,headers,footers,footnotes"


def _unwrap(tool: Any) -> Any:
    """Unwrap the decorated tool function to the original implementation."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _expected_tab_fields(document_fields: str) -> str:
    """Build the exact bounded tabs mask with three nested childTabs levels."""
    level_3: str = f"tabProperties(tabId),documentTab({document_fields})"
    level_2: str = (
        f"tabProperties(tabId),documentTab({document_fields}),childTabs({level_3})"
    )
    level_1: str = (
        f"tabProperties(tabId),documentTab({document_fields}),childTabs({level_2})"
    )
    root: str = (
        f"tabProperties(tabId),documentTab({document_fields}),childTabs({level_1})"
    )
    return f"revisionId,tabs({root})"


def _paragraph_element(
    start: int,
    end: int,
    text: str,
    style: str | None = "NORMAL_TEXT",
    in_list: bool = False,
) -> Dict[str, Any]:
    paragraph: Dict[str, Any] = {
        "elements": [{"textRun": {"content": text}}],
    }
    if style is not None:
        paragraph["paragraphStyle"] = {"namedStyleType": style}
    if in_list:
        paragraph["bullet"] = {"listId": "list-1", "nestingLevel": 0}
    return {"startIndex": start, "endIndex": end, "paragraph": paragraph}


def _body(payload: Any = None, error: BaseException | None = None) -> Mock:
    if error is not None:
        return Mock(execute=Mock(side_effect=error))
    return Mock(execute=Mock(return_value=payload))


def _service_with_get_responses(responses: List[Mock]) -> Mock:
    service = Mock()
    documents = service.documents.return_value
    documents.get.side_effect = responses
    documents.batchUpdate.return_value.execute.return_value = {"replies": [{}]}
    return service


def _empty_requests(*args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
    return []


def _patch_slow_to_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(1)
        return {}

    monkeypatch.setattr(docs_helpers, "get_google_api_timeout", lambda: 0.001)
    monkeypatch.setattr(docs_helpers.asyncio, "to_thread", slow_to_thread)


def _service_with_isolated_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Mock, Mock, Mock, Mock, Mock, Mock]:
    service = Mock()
    service._http = SimpleNamespace(credentials=AnonymousCredentials())
    request = Mock()
    service.documents.return_value.get.return_value = request
    raw_http = Mock()
    transport = Mock()
    http_factory = Mock(return_value=raw_http)
    authorized_factory = Mock(return_value=transport)
    monkeypatch.setattr(docs_helpers, "httplib2", SimpleNamespace(Http=http_factory))
    monkeypatch.setattr(
        docs_helpers,
        "google_auth_httplib2",
        SimpleNamespace(AuthorizedHttp=authorized_factory),
    )
    return service, request, transport, raw_http, http_factory, authorized_factory


class TestReceiptGetKwargs:
    def test_default_body_mask(self) -> None:
        kwargs = receipt_get_kwargs(DOC_ID)

        assert kwargs == {"documentId": DOC_ID, "fields": DEFAULT_BODY_FIELDS}
        assert kwargs["fields"] == (
            "revisionId,body(content(startIndex,endIndex,"
            "paragraph(paragraphStyle(namedStyleType),bullet,"
            "elements(textRun(content)))))"
        )
        assert "includeTabsContent" not in kwargs

    def test_first_tab_segment_mask(self) -> None:
        kwargs = receipt_get_kwargs(DOC_ID, segment_id="kix.header")

        assert kwargs == {
            "documentId": DOC_ID,
            "fields": "revisionId,headers,footers,footnotes",
        }
        assert "includeTabsContent" not in kwargs

    def test_explicit_tab_body_mask(self) -> None:
        kwargs = receipt_get_kwargs(DOC_ID, tab_id="t.child")

        assert kwargs == {
            "documentId": DOC_ID,
            "includeTabsContent": True,
            "fields": _expected_tab_fields(BODY_FIELDS),
        }
        assert kwargs["fields"].count("childTabs(") == 3

    def test_explicit_tab_segment_mask(self) -> None:
        kwargs = receipt_get_kwargs(DOC_ID, tab_id="t.child", segment_id="kix.header")

        assert kwargs == {
            "documentId": DOC_ID,
            "includeTabsContent": True,
            "fields": _expected_tab_fields("headers,footers,footnotes"),
        }
        assert kwargs["fields"].count("childTabs(") == 3


class TestPreWriteRevisionRead:
    @pytest.mark.asyncio
    async def test_uses_revision_only_mask(self) -> None:
        service = Mock()
        get_mock = service.documents.return_value.get
        get_mock.return_value.execute.return_value = {"revisionId": "rev-1"}

        revision = await get_document_revision(service, DOC_ID)

        assert revision == "rev-1"
        get_mock.assert_called_once_with(documentId=DOC_ID, fields="revisionId")

    @pytest.mark.asyncio
    async def test_uses_isolated_transport_and_closes_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (
            service,
            request,
            transport,
            raw_http,
            http_factory,
            authorized_factory,
        ) = _service_with_isolated_transport(monkeypatch)
        request.execute.return_value = {"revisionId": "rev-1"}
        monkeypatch.setattr(docs_helpers, "get_google_api_timeout", lambda: 7)

        revision = await get_document_revision(service, DOC_ID)

        assert revision == "rev-1"
        http_factory.assert_called_once_with(timeout=7)
        authorized_factory.assert_called_once_with(
            service._http.credentials, http=raw_http
        )
        assert request.http is transport
        request.execute.assert_called_once_with()
        transport.close.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_timed_out_read_closes_isolated_transport_after_worker_finishes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (
            service,
            request,
            transport,
            _raw_http,
            _http_factory,
            _authorized_factory,
        ) = _service_with_isolated_transport(monkeypatch)
        started = threading.Event()
        release_worker = threading.Event()
        transport_closed = threading.Event()
        transport.close.side_effect = transport_closed.set

        def slow_execute() -> Dict[str, Any]:
            started.set()
            release_worker.wait(timeout=2)
            return {"revisionId": "rev-1"}

        async def wait_for_after_started(awaitable: Any, timeout: float) -> Any:
            assert timeout == 7
            task = asyncio.ensure_future(awaitable)
            assert await asyncio.to_thread(started.wait, 2)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            raise TimeoutError("test timeout after worker started")

        request.execute.side_effect = slow_execute
        monkeypatch.setattr(docs_helpers, "get_google_api_timeout", lambda: 7)
        monkeypatch.setattr(
            docs_helpers,
            "asyncio",
            SimpleNamespace(
                to_thread=asyncio.to_thread,
                wait_for=wait_for_after_started,
            ),
        )

        try:
            revision = await get_document_revision(service, DOC_ID)
            assert revision is None
            assert started.is_set()
            transport.close.assert_not_called()
        finally:
            release_worker.set()

        assert await asyncio.wait_for(
            asyncio.to_thread(transport_closed.wait, 2), timeout=3
        )
        transport.close.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_returns_none_on_timeout(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _patch_slow_to_thread(monkeypatch)
        service = Mock()

        with caplog.at_level(logging.WARNING, logger="gdocs.docs_helpers"):
            revision = await get_document_revision(service, DOC_ID)

        assert revision is None
        assert "TimeoutError" in caplog.text

    @pytest.mark.asyncio
    async def test_returns_none_on_timeout_config_value_error(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(
            docs_helpers,
            "get_google_api_timeout",
            Mock(side_effect=ValueError("invalid timeout")),
        )
        service = Mock()

        with caplog.at_level(logging.WARNING, logger="gdocs.docs_helpers"):
            revision = await get_document_revision(service, DOC_ID)

        assert revision is None
        assert "ValueError" in caplog.text
        service.documents.return_value.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_returns_none_on_generic_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        service = Mock()
        service.documents.return_value.get.return_value.execute.side_effect = (
            RuntimeError("raw pre-read detail")
        )

        with caplog.at_level(logging.WARNING, logger="gdocs.docs_helpers"):
            revision = await get_document_revision(service, DOC_ID)

        assert revision is None
        assert "RuntimeError" in caplog.text
        assert "raw pre-read detail" not in caplog.text


class TestPostWriteReadback:
    @pytest.mark.asyncio
    async def test_default_body_uses_exact_get_kwargs_and_snapshots(
        self,
    ) -> None:
        service = Mock()
        get_mock = service.documents.return_value.get
        get_mock.return_value.execute.return_value = {
            "revisionId": "rev-2",
            "body": {
                "content": [_paragraph_element(1, 10, "Title\n", style="HEADING_1")]
            },
        }

        metadata = await read_paragraph_write_receipt(
            service, DOC_ID, 1, 10, revision_before="rev-1"
        )

        get_mock.assert_called_once_with(documentId=DOC_ID, fields=DEFAULT_BODY_FIELDS)
        assert "includeTabsContent" not in get_mock.call_args.kwargs
        assert metadata["revision_before"] == "rev-1"
        assert metadata["revision_after"] == "rev-2"
        assert metadata["document_length"] == 10
        assert metadata["readback_available"] is True
        assert metadata["affected_range"] == [
            {
                "start_index": 1,
                "end_index": 10,
                "named_style": "HEADING_1",
                "in_list": False,
                "text_preview": "Title\n",
            }
        ]

    @pytest.mark.asyncio
    async def test_explicit_tab_body_uses_exact_get_kwargs_and_selects_child(
        self,
    ) -> None:
        service = Mock()
        get_mock = service.documents.return_value.get
        get_mock.return_value.execute.return_value = {
            "revisionId": "rev-2",
            "tabs": [
                {
                    "tabProperties": {"tabId": "t.parent"},
                    "documentTab": {
                        "body": {"content": [_paragraph_element(1, 8, "Parent\n")]}
                    },
                    "childTabs": [
                        {
                            "tabProperties": {"tabId": "t.child"},
                            "documentTab": {
                                "body": {
                                    "content": [
                                        _paragraph_element(
                                            1, 12, "Child body\n", style="HEADING_2"
                                        )
                                    ]
                                }
                            },
                        }
                    ],
                }
            ],
        }

        metadata = await read_paragraph_write_receipt(
            service,
            DOC_ID,
            1,
            12,
            revision_before="rev-1",
            tab_id="t.child",
        )

        get_mock.assert_called_once_with(
            documentId=DOC_ID,
            includeTabsContent=True,
            fields=_expected_tab_fields(BODY_FIELDS),
        )
        assert metadata["revision_after"] == "rev-2"
        assert metadata["readback_available"] is True
        assert metadata["affected_range"][0]["text_preview"] == "Child body\n"
        assert metadata["affected_range"][0]["named_style"] == "HEADING_2"

    @pytest.mark.asyncio
    async def test_explicit_tab_segment_uses_exact_get_kwargs_and_selects_header(
        self,
    ) -> None:
        service = Mock()
        get_mock = service.documents.return_value.get
        get_mock.return_value.execute.return_value = {
            "revisionId": "rev-2",
            "tabs": [
                {
                    "tabProperties": {"tabId": "t.parent"},
                    "documentTab": {
                        "headers": {
                            "kix.header": {
                                "content": [_paragraph_element(1, 8, "Parent\n")]
                            }
                        }
                    },
                    "childTabs": [
                        {
                            "tabProperties": {"tabId": "t.child"},
                            "documentTab": {
                                "headers": {
                                    "kix.header": {
                                        "content": [
                                            _paragraph_element(1, 8, "Header\n")
                                        ]
                                    }
                                }
                            },
                        }
                    ],
                }
            ],
        }

        metadata = await read_paragraph_write_receipt(
            service,
            DOC_ID,
            1,
            8,
            revision_before="rev-1",
            tab_id="t.child",
            segment_id="kix.header",
        )

        get_mock.assert_called_once_with(
            documentId=DOC_ID,
            includeTabsContent=True,
            fields=_expected_tab_fields("headers,footers,footnotes"),
        )
        assert metadata["readback_available"] is True
        assert metadata["affected_range"][0]["text_preview"] == "Header\n"

    @pytest.mark.asyncio
    async def test_first_tab_segment_uses_exact_get_kwargs_and_selects_header(
        self,
    ) -> None:
        service = Mock()
        get_mock = service.documents.return_value.get
        get_mock.return_value.execute.return_value = {
            "revisionId": "rev-2",
            "headers": {
                "kix.header": {"content": [_paragraph_element(1, 8, "Header\n")]}
            },
        }

        metadata = await read_paragraph_write_receipt(
            service,
            DOC_ID,
            1,
            8,
            revision_before="rev-1",
            segment_id="kix.header",
        )

        get_mock.assert_called_once_with(
            documentId=DOC_ID, fields=FIRST_TAB_SEGMENT_FIELDS
        )
        assert "includeTabsContent" not in get_mock.call_args.kwargs
        assert metadata["revision_after"] == "rev-2"
        assert metadata["readback_available"] is True
        assert metadata["affected_range"][0]["text_preview"] == "Header\n"

    @pytest.mark.asyncio
    async def test_uses_isolated_transport_and_closes_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (
            service,
            request,
            transport,
            raw_http,
            http_factory,
            authorized_factory,
        ) = _service_with_isolated_transport(monkeypatch)
        request.execute.return_value = {
            "revisionId": "rev-2",
            "body": {
                "content": [_paragraph_element(1, 10, "Title\n", style="HEADING_1")]
            },
        }
        monkeypatch.setattr(docs_helpers, "get_google_api_timeout", lambda: 7)

        metadata = await read_paragraph_write_receipt(service, DOC_ID, 1, 10)

        assert metadata["revision_after"] == "rev-2"
        assert metadata["readback_available"] is True
        http_factory.assert_called_once_with(timeout=7)
        authorized_factory.assert_called_once_with(
            service._http.credentials, http=raw_http
        )
        assert request.http is transport
        request.execute.assert_called_once_with()
        transport.close.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_successful_read_without_top_level_paragraphs_is_not_failed(
        self,
    ) -> None:
        service = Mock()
        service.documents.return_value.get.return_value.execute.return_value = {
            "revisionId": "rev-2",
            "body": {
                "content": [
                    {"startIndex": 1, "endIndex": 5, "table": {"rows": 1, "columns": 1}}
                ]
            },
        }

        metadata = await read_paragraph_write_receipt(service, DOC_ID, 1, 5)

        assert metadata["revision_after"] == "rev-2"
        assert metadata["readback_available"] is True
        assert metadata["affected_range"] == []

    @pytest.mark.asyncio
    async def test_timeout_returns_unavailable_metadata(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _patch_slow_to_thread(monkeypatch)
        service = Mock()

        with caplog.at_level(logging.WARNING, logger="gdocs.docs_helpers"):
            metadata = await read_paragraph_write_receipt(
                service, DOC_ID, 1, 10, revision_before="rev-1"
            )

        assert metadata["revision_before"] == "rev-1"
        assert metadata["revision_after"] is None
        assert metadata["affected_range"] == []
        assert metadata["readback_available"] is False
        assert "TimeoutError" in caplog.text

    @pytest.mark.asyncio
    async def test_timeout_config_value_error_returns_unavailable_metadata(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(
            docs_helpers,
            "get_google_api_timeout",
            Mock(side_effect=ValueError("invalid timeout")),
        )
        service = Mock()

        with caplog.at_level(logging.WARNING, logger="gdocs.docs_helpers"):
            metadata = await read_paragraph_write_receipt(
                service, DOC_ID, 1, 10, revision_before="rev-1"
            )

        assert metadata["readback_available"] is False
        assert "ValueError" in caplog.text
        service.documents.return_value.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_generic_failure_returns_unavailable_metadata(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        service = Mock()
        service.documents.return_value.get.return_value.execute.side_effect = (
            RuntimeError("raw post-read detail")
        )

        with caplog.at_level(logging.WARNING, logger="gdocs.docs_helpers"):
            metadata = await read_paragraph_write_receipt(
                service, DOC_ID, 1, 10, revision_before="rev-1"
            )

        assert metadata["revision_before"] == "rev-1"
        assert metadata["revision_after"] is None
        assert metadata["readback_available"] is False
        assert "RuntimeError" in caplog.text
        assert "raw post-read detail" not in caplog.text

    @pytest.mark.asyncio
    async def test_missing_target_segment_returns_unavailable_metadata(
        self,
    ) -> None:
        service = Mock()
        get_mock = service.documents.return_value.get
        get_mock.return_value.execute.return_value = {
            "revisionId": "rev-2",
            "headers": {},
        }

        metadata = await read_paragraph_write_receipt(
            service,
            DOC_ID,
            1,
            10,
            revision_before="rev-1",
            segment_id="kix.missing",
        )

        assert metadata["revision_after"] == "rev-2"
        assert metadata["readback_available"] is False


class TestParagraphStyleReceiptFormatting:
    def test_unavailable_snapshot_preserves_base_and_hides_error_detail(
        self,
    ) -> None:
        result = format_paragraph_style_receipt(
            "Applied paragraph formatting (HEADING_1) to range 1-10.",
            URL,
            {
                "revision_before": "rev-1",
                "revision_after": None,
                "readback_available": False,
                "affected_range": [],
            },
        )

        assert result.startswith(
            "Applied paragraph formatting (HEADING_1) to range 1-10."
        )
        assert "Revision: rev-1 -> unknown." in result
        assert (
            "Verification snapshot unavailable (post-write readback failed or "
            "timed out); the write succeeded." in result
        )
        assert "RuntimeError" not in result
        assert result.endswith(f"Link: {URL}")

    def test_empty_snapshot_has_distinct_notice_from_read_failure(self) -> None:
        result = format_paragraph_style_receipt(
            "Applied paragraph formatting (HEADING_1) to range 1-10.",
            URL,
            {
                "revision_before": "rev-1",
                "revision_after": "rev-2",
                "readback_available": True,
                "affected_range": [],
            },
        )

        assert "Revision: rev-1 -> rev-2." in result
        assert (
            "No top-level paragraph snapshot available for this range "
            "(table cells are not inspected)." in result
        )
        assert "Verification snapshot unavailable" not in result
        assert "failed or timed out" not in result
        assert result.endswith(f"Link: {URL}")

    def test_snapshot_formatting_includes_target_style_and_preview(self) -> None:
        result = format_paragraph_style_receipt(
            "Applied paragraph formatting (HEADING_1) to range 1-10.",
            URL,
            {
                "revision_before": "rev-1",
                "revision_after": "rev-2",
                "readback_available": True,
                "tab_id": "t.child",
                "segment_id": None,
                "document_length": 10,
                "affected_range": [
                    {
                        "start_index": 1,
                        "end_index": 10,
                        "named_style": "HEADING_1",
                        "in_list": True,
                        "text_preview": "Title\n",
                    }
                ],
            },
        )

        assert "Revision: rev-1 -> rev-2." in result
        assert "Target tab: t.child, segment: body." in result
        assert "Document length: 10." in result
        assert "Affected range after edit:" in result
        assert '[1-10] HEADING_1, in list: "Title"' in result
        assert result.endswith(f"Link: {URL}")


class TestPublicToolReceiptWiring:
    @pytest.mark.asyncio
    async def test_default_body_success_reports_receipt(self) -> None:
        post_doc = {
            "revisionId": "rev-2",
            "body": {
                "content": [_paragraph_element(1, 10, "Title\n", style="HEADING_1")]
            },
        }
        service = _service_with_get_responses(
            [_body({"revisionId": "rev-1"}), _body(post_doc)]
        )

        result = await _unwrap(docs_tools.update_paragraph_style)(
            service=service,
            user_google_email="user@example.com",
            document_id=DOC_ID,
            start_index=1,
            end_index=10,
            heading_level=1,
        )

        get_mock = service.documents.return_value.get
        assert get_mock.call_count == 2
        assert get_mock.call_args_list[0].kwargs == {
            "documentId": DOC_ID,
            "fields": "revisionId",
        }
        assert get_mock.call_args_list[1].kwargs == {
            "documentId": DOC_ID,
            "fields": DEFAULT_BODY_FIELDS,
        }
        assert result.startswith(
            f"Applied paragraph formatting (HEADING_1) to range 1-10 in "
            f"document {DOC_ID}."
        )
        assert "Revision: rev-1 -> rev-2." in result
        assert "Document length: 10." in result
        assert '[1-10] HEADING_1: "Title"' in result
        assert result.endswith(f"Link: {URL}")
        service.documents.return_value.batchUpdate.return_value.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_explicit_tab_body_success_reports_child_snapshot(self) -> None:
        post_doc = {
            "revisionId": "rev-2",
            "tabs": [
                {
                    "tabProperties": {"tabId": "t.parent"},
                    "documentTab": {
                        "body": {"content": [_paragraph_element(1, 8, "Parent\n")]}
                    },
                    "childTabs": [
                        {
                            "tabProperties": {"tabId": "t.child"},
                            "documentTab": {
                                "body": {
                                    "content": [
                                        _paragraph_element(
                                            1, 12, "Child body\n", style="HEADING_2"
                                        )
                                    ]
                                }
                            },
                        }
                    ],
                }
            ],
        }
        service = _service_with_get_responses(
            [_body({"revisionId": "rev-1"}), _body(post_doc)]
        )

        result = await _unwrap(docs_tools.update_paragraph_style)(
            service=service,
            user_google_email="user@example.com",
            document_id=DOC_ID,
            start_index=1,
            end_index=12,
            heading_level=2,
            tab_id="t.child",
        )

        get_mock = service.documents.return_value.get
        assert get_mock.call_args_list[1].kwargs == {
            "documentId": DOC_ID,
            "includeTabsContent": True,
            "fields": _expected_tab_fields(BODY_FIELDS),
        }
        assert "Target tab: t.child, segment: body." in result
        assert '[1-12] HEADING_2: "Child body"' in result
        assert "Parent" not in result

    @pytest.mark.asyncio
    async def test_explicit_tab_segment_success_reports_header_snapshot(self) -> None:
        post_doc = {
            "revisionId": "rev-2",
            "tabs": [
                {
                    "tabProperties": {"tabId": "t.child"},
                    "documentTab": {
                        "headers": {
                            "kix.header": {
                                "content": [_paragraph_element(1, 8, "Header\n")]
                            }
                        }
                    },
                }
            ],
        }
        service = _service_with_get_responses(
            [_body({"revisionId": "rev-1"}), _body(post_doc)]
        )

        result = await _unwrap(docs_tools.update_paragraph_style)(
            service=service,
            user_google_email="user@example.com",
            document_id=DOC_ID,
            start_index=1,
            end_index=8,
            alignment="CENTER",
            tab_id="t.child",
            segment_id="kix.header",
        )

        get_mock = service.documents.return_value.get
        assert get_mock.call_args_list[1].kwargs == {
            "documentId": DOC_ID,
            "includeTabsContent": True,
            "fields": _expected_tab_fields("headers,footers,footnotes"),
        }
        assert "Target tab: t.child, segment: kix.header." in result
        assert '[1-8] NORMAL_TEXT: "Header"' in result

    @pytest.mark.asyncio
    async def test_first_tab_segment_success_reports_header_snapshot(self) -> None:
        post_doc = {
            "revisionId": "rev-2",
            "headers": {
                "kix.header": {"content": [_paragraph_element(1, 8, "Header\n")]}
            },
        }
        service = _service_with_get_responses(
            [_body({"revisionId": "rev-1"}), _body(post_doc)]
        )

        result = await _unwrap(docs_tools.update_paragraph_style)(
            service=service,
            user_google_email="user@example.com",
            document_id=DOC_ID,
            start_index=1,
            end_index=8,
            alignment="CENTER",
            segment_id="kix.header",
        )

        get_mock = service.documents.return_value.get
        assert get_mock.call_args_list[1].kwargs == {
            "documentId": DOC_ID,
            "fields": FIRST_TAB_SEGMENT_FIELDS,
        }
        assert "includeTabsContent" not in get_mock.call_args_list[1].kwargs
        assert "Target tab: first, segment: kix.header." in result
        assert '[1-8] NORMAL_TEXT: "Header"' in result

    @pytest.mark.asyncio
    async def test_post_read_failure_preserves_base_confirmation(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        service = _service_with_get_responses(
            [
                _body({"revisionId": "rev-1"}),
                _body(error=RuntimeError("raw post-read secret")),
            ]
        )

        with caplog.at_level(logging.WARNING, logger="gdocs.docs_helpers"):
            result = await _unwrap(docs_tools.update_paragraph_style)(
                service=service,
                user_google_email="user@example.com",
                document_id=DOC_ID,
                start_index=1,
                end_index=10,
                heading_level=1,
            )

        assert result.startswith(
            f"Applied paragraph formatting (HEADING_1) to range 1-10 in "
            f"document {DOC_ID}."
        )
        assert "Revision: rev-1 -> unknown." in result
        assert (
            "Verification snapshot unavailable (post-write readback failed or "
            "timed out); the write succeeded." in result
        )
        assert "raw post-read secret" not in result
        assert "RuntimeError" in caplog.text
        assert result.endswith(f"Link: {URL}")
        service.documents.return_value.batchUpdate.return_value.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_pre_read_failure_still_writes_and_reads_receipt(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        post_doc = {
            "revisionId": "rev-2",
            "body": {
                "content": [_paragraph_element(1, 10, "Title\n", style="HEADING_1")]
            },
        }
        service = _service_with_get_responses(
            [
                _body(error=RuntimeError("raw pre-read secret")),
                _body(post_doc),
            ]
        )

        with caplog.at_level(logging.WARNING, logger="gdocs.docs_helpers"):
            result = await _unwrap(docs_tools.update_paragraph_style)(
                service=service,
                user_google_email="user@example.com",
                document_id=DOC_ID,
                start_index=1,
                end_index=10,
                heading_level=1,
            )

        assert result.startswith(
            f"Applied paragraph formatting (HEADING_1) to range 1-10 in "
            f"document {DOC_ID}."
        )
        assert "Revision: unknown -> rev-2." in result
        assert '[1-10] HEADING_1: "Title"' in result
        assert "raw pre-read secret" not in result
        assert "RuntimeError" in caplog.text
        service.documents.return_value.batchUpdate.return_value.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_write_failure_skips_post_read(self) -> None:
        service = _service_with_get_responses([_body({"revisionId": "rev-1"})])
        service.documents.return_value.batchUpdate.return_value.execute.side_effect = (
            RuntimeError("write failed")
        )

        with pytest.raises(RuntimeError, match="write failed"):
            await _unwrap(docs_tools.update_paragraph_style)(
                service=service,
                user_google_email="user@example.com",
                document_id=DOC_ID,
                start_index=1,
                end_index=10,
                heading_level=1,
            )

        get_mock = service.documents.return_value.get
        get_mock.assert_called_once_with(documentId=DOC_ID, fields="revisionId")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("overrides", "expected_prefix"),
        [
            ({"start_index": -1}, "Error: start_index must be >= 0"),
            ({"end_index": 1}, "Error: end_index must be greater than start_index"),
            (
                {"list_type": "INVALID"},
                "Error: list_type must be one of:",
            ),
            (
                {"list_nesting_level": 1},
                "Error: list_nesting_level requires list_type parameter",
            ),
            (
                {"bullet_preset": "BULLET_CHECKBOX"},
                "Error: bullet_preset requires list_type",
            ),
            (
                {"border_width": -1, "list_type": "UNORDERED"},
                "Error: border_width must be positive",
            ),
        ],
    )
    async def test_validation_failure_skips_all_document_reads(
        self, overrides: Dict[str, Any], expected_prefix: str
    ) -> None:
        service = Mock()

        call_kwargs: Dict[str, Any] = {
            "service": service,
            "user_google_email": "user@example.com",
            "document_id": DOC_ID,
            "start_index": 1,
            "end_index": 10,
            "heading_level": 1,
        }
        call_kwargs.update(overrides)

        result = await _unwrap(docs_tools.update_paragraph_style)(**call_kwargs)

        assert result.startswith(expected_prefix)
        service.documents.return_value.get.assert_not_called()
        service.documents.return_value.batchUpdate.return_value.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_op_path_skips_all_document_reads(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(docs_tools, "create_bullet_list_request", _empty_requests)
        service = Mock()

        result = await _unwrap(docs_tools.update_paragraph_style)(
            service=service,
            user_google_email="user@example.com",
            document_id=DOC_ID,
            start_index=1,
            end_index=10,
            list_type="UNORDERED",
        )

        assert (
            result
            == f"No paragraph style changes or list creation specified for document {DOC_ID}"
        )
        service.documents.return_value.get.assert_not_called()
        service.documents.return_value.batchUpdate.return_value.execute.assert_not_called()


class TestSnapshotAndRangeHelpers:
    def test_snapshot_paragraph_range_caps_paragraphs_and_previews(self) -> None:
        long_text: str = "A" * 40 + "B" * 80
        elements: List[Dict[str, Any]] = [
            {"startIndex": 0, "endIndex": 1, "sectionBreak": {}},
            {
                "startIndex": 1,
                "endIndex": 122,
                "paragraph": {
                    "elements": [
                        {"textRun": {"content": "A" * 40}},
                        {"textRun": {"content": "B" * 80}},
                    ],
                    "paragraphStyle": {"namedStyleType": "HEADING_1"},
                    "bullet": {"listId": "list-1"},
                },
            },
        ]
        for index in range(25):
            start = 1000 + index * 10
            elements.append(_paragraph_element(start, start + 5, f"item-{index}\n"))

        snapshot = snapshot_paragraph_range(elements, 0, 10000)

        assert len(snapshot) == 20
        assert set(snapshot[0]) == {
            "start_index",
            "end_index",
            "named_style",
            "in_list",
            "text_preview",
        }
        assert snapshot[0]["start_index"] == 1
        assert snapshot[0]["end_index"] == 122
        assert snapshot[0]["named_style"] == "HEADING_1"
        assert snapshot[0]["in_list"] is True
        assert snapshot[0]["text_preview"] == long_text[:80]
        assert len(snapshot[0]["text_preview"]) == 80
        assert snapshot[-1]["start_index"] == 1000 + 18 * 10
        assert snapshot[-1]["text_preview"] == "item-18\n"

    def test_snapshot_paragraph_range_requires_overlap_and_skips_other_elements(
        self,
    ) -> None:
        elements: List[Dict[str, Any]] = [
            {"startIndex": 0, "endIndex": 1, "sectionBreak": {}},
            _paragraph_element(1, 5, "Before\n"),
            _paragraph_element(10, 15, "Inside\n", style=None),
            _paragraph_element(20, 25, "After\n"),
        ]

        snapshot = snapshot_paragraph_range(elements, 10, 15)

        assert snapshot == [
            {
                "start_index": 10,
                "end_index": 15,
                "named_style": None,
                "in_list": False,
                "text_preview": "Inside\n",
            }
        ]

    def test_request_receipt_range_does_not_widen_for_nested_list_tab_insertion(
        self,
    ) -> None:
        requests = create_bullet_list_request(
            1,
            30,
            "UNORDERED",
            nesting_level=1,
            paragraph_start_indices=[1, 10, 20, 28],
        )
        bullets = next(
            request["createParagraphBullets"]
            for request in requests
            if "createParagraphBullets" in request
        )

        assert bullets["range"]["endIndex"] == 34
        assert request_receipt_range(requests, 1, 30) == (1, 30)

        shifted_trailing = _paragraph_element(32, 36, "Trailing\n")
        assert snapshot_paragraph_range([shifted_trailing], 1, 30) == []

    def test_request_receipt_range_reduces_end_for_removed_leading_tabs(
        self,
    ) -> None:
        requests = create_bullet_list_request(1, 4, "UNORDERED", nesting_level=0)

        assert request_receipt_range(requests, 1, 4, removed_leading_tabs=1) == (1, 3)

        paragraphs = [
            _paragraph_element(1, 3, "A\n"),
            _paragraph_element(3, 5, "B\n"),
        ]
        assert snapshot_paragraph_range(paragraphs, 1, 3) == [
            {
                "start_index": 1,
                "end_index": 3,
                "named_style": "NORMAL_TEXT",
                "in_list": False,
                "text_preview": "A\n",
            }
        ]

    def test_request_receipt_range_keeps_caller_range_when_requests_do_not_expand(
        self,
    ) -> None:
        requests = create_bullet_list_request(1, 10, "UNORDERED", nesting_level=0)

        assert request_receipt_range(requests, 1, 10) == (1, 10)
