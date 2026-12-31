"""export_doc_to_pdf: single Doc tab, single sheet, page setup."""

import logging
from typing import Any, Callable
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastmcp.exceptions import ToolError, ValidationError

from core.server import server
from core.utils import RATE_LIMIT_HINT, UserInputError, handle_http_errors
from gdocs import docs_pdf_export
from gdocs.docs_pdf_export import (
    build_doc_tab_export_url,
    build_sheet_export_url,
    fetch_pdf,
    resolve_doc_tab,
    resolve_sheet,
)
from gdocs.docs_tools import export_doc_to_pdf

PDF = b"%PDF-1.4\n%fake\n"


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://x")
    return httpx.HTTPStatusError(
        "boom", request=request, response=httpx.Response(status, request=request)
    )


def _unwrap(tool: Any) -> Callable[..., Any]:
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def _drive(mime_type: str, name: str = "Report") -> MagicMock:
    service = MagicMock()
    service._http.credentials.token = "tok"
    service.files().get().execute.return_value = {
        "id": "F",
        "name": name,
        "mimeType": mime_type,
        "webViewLink": "https://docs.google.com/x",
    }
    service.files().create().execute.return_value = {
        "id": "NEW",
        "webViewLink": "https://drive/new",
    }
    return service


def test_doc_tab_url() -> None:
    q = _query(build_doc_tab_export_url("D", "t.abc"))
    assert q == {"format": "pdf", "tab": "t.abc"}


def test_sheet_url_maps_page_setup() -> None:
    url = build_sheet_export_url(
        "S",
        261485773,
        {
            "size": "Letter",
            "portrait": False,
            "fit": "width",
            "gridlines": False,
            "sheet_names": False,
            "print_title": False,
            "page_numbers": False,
            "range": "A1:D29",
            "margins": {"top": 0.5, "left": 0.25},
            "repeat_frozen_rows": False,
        },
    )
    assert url.startswith("https://docs.google.com/spreadsheets/d/S/export?")
    assert _query(url) == {
        "format": "pdf",
        "gid": "261485773",
        "size": "letter",
        "portrait": "false",
        "scale": "2",
        "gridlines": "false",
        "sheetnames": "false",
        "printtitle": "false",
        "pagenum": "UNDEFINED",
        "range": "A1:D29",
        "top_margin": "0.5",
        "left_margin": "0.25",
        "fzr": "false",
    }


def test_sheet_url_sends_only_given_options() -> None:
    assert _query(build_sheet_export_url("S", 0, None)) == {
        "format": "pdf",
        "gid": "0",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setup, message",
    [
        ({"orientation": "landscape"}, "page_setup.orientation"),
        ({"fit": "stretch"}, "page_setup.fit"),
        ({"margins": {"inner": 1}}, "page_setup.margins.inner"),
        ('{"orientation": "landscape"}', "page_setup.orientation"),
    ],
)
async def test_tool_rejects_bad_page_setup(
    setup: dict[str, Any] | str, message: str
) -> None:
    tool = await server.get_tool("export_doc_to_pdf")
    with pytest.raises(ValidationError, match=message):
        await tool.run(
            {
                "user_google_email": "u@example.com",
                "document_id": "S",
                "page_setup": setup,
            }
        )


def test_range_needs_a_sheet() -> None:
    with pytest.raises(UserInputError, match="range needs"):
        build_sheet_export_url("S", None, {"range": "A1:B2"})


def _api(result: dict[str, Any]) -> MagicMock:
    api = MagicMock()
    api.documents().get().execute.return_value = result
    api.spreadsheets().get().execute.return_value = result
    return api


@pytest.mark.asyncio
async def test_unknown_tab_lists_tabs() -> None:
    doc = {
        "tabs": [
            {"tabProperties": {"tabId": "t.1", "title": "2026-10"}},
            {
                "tabProperties": {"tabId": "t.2", "title": "2026-11"},
                "childTabs": [{"tabProperties": {"tabId": "t.3", "title": "Notes"}}],
            },
        ]
    }
    with patch.object(docs_pdf_export, "build_google_service", return_value=_api(doc)):
        assert await resolve_doc_tab(_drive(""), "D", "t.3") == "Notes"
        with pytest.raises(ToolError) as exc:
            await resolve_doc_tab(_drive(""), "D", "t.9")
    assert "t.1 (2026-10), t.2 (2026-11), t.3 (Notes)" in str(exc.value)


@pytest.mark.asyncio
async def test_unknown_tab_listing_stays_out_of_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    doc = {"tabs": [{"tabProperties": {"tabId": "t.1", "title": "Salary review"}}]}
    wrapped = handle_http_errors("export_doc_to_pdf", service_type="drive")(
        resolve_doc_tab
    )
    with (
        patch.object(docs_pdf_export, "build_google_service", return_value=_api(doc)),
        caplog.at_level(logging.DEBUG),
        pytest.raises(ToolError, match="Salary review"),
    ):
        await wrapped(_drive(""), "D", "t.9")
    assert "Salary review" not in caplog.text


@pytest.mark.asyncio
async def test_resolve_sheet_by_name_or_gid() -> None:
    meta = {
        "sheets": [
            {"properties": {"sheetId": 1, "title": "2026-10"}},
            {"properties": {"sheetId": 261485773, "title": "2026-11"}},
        ]
    }
    with patch.object(docs_pdf_export, "build_google_service", return_value=_api(meta)):
        drive = _drive("")
        assert await resolve_sheet(drive, "S", "2026-11", None) == (
            261485773,
            "2026-11",
        )
        assert await resolve_sheet(drive, "S", None, 261485773) == (
            261485773,
            "2026-11",
        )
        with pytest.raises(ToolError, match="2026-10 \\(gid 1\\)"):
            await resolve_sheet(drive, "S", "2026-12", None)


@pytest.mark.asyncio
async def test_fetch_pdf_rejects_sign_in_page() -> None:
    html = b"<!DOCTYPE html><html>Sign in</html>"
    with patch.object(
        docs_pdf_export, "download_http_url_bytes", AsyncMock(return_value=html)
    ):
        with pytest.raises(UserInputError, match="did not return a PDF"):
            await fetch_pdf(_drive(""), "https://x", "f")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 501, 503])
async def test_fetch_pdf_retries_once_on_429_and_5xx(status: int) -> None:
    download = AsyncMock(side_effect=[_status_error(status), PDF])
    with (
        patch.object(docs_pdf_export, "download_http_url_bytes", download),
        patch.object(docs_pdf_export, "_RETRY_DELAY_SECONDS", 0),
    ):
        assert await fetch_pdf(_drive(""), "https://x", "f") == PDF
    assert download.await_count == 2
    assert download.await_args.kwargs["headers"] == {"Authorization": "Bearer tok"}


@pytest.mark.asyncio
@pytest.mark.parametrize("statuses", [[403], [503, 503]])
async def test_fetch_pdf_gives_up(statuses: list[int]) -> None:
    download = AsyncMock(side_effect=[_status_error(s) for s in statuses])
    with (
        patch.object(docs_pdf_export, "download_http_url_bytes", download),
        patch.object(docs_pdf_export, "_RETRY_DELAY_SECONDS", 0),
    ):
        with pytest.raises(UserInputError, match=f"HTTP {statuses[-1]}"):
            await fetch_pdf(_drive(""), "https://x", "f")
    assert download.await_count == len(statuses)


@pytest.mark.asyncio
async def test_fetch_pdf_rate_limit_gives_retry_guidance() -> None:
    download = AsyncMock(side_effect=[_status_error(429), _status_error(429)])
    with (
        patch.object(docs_pdf_export, "download_http_url_bytes", download),
        patch.object(docs_pdf_export, "_RETRY_DELAY_SECONDS", 0),
    ):
        with pytest.raises(ToolError) as excinfo:
            await fetch_pdf(_drive(""), "https://x", "f")
    assert str(excinfo.value) == f"PDF export failed: HTTP 429. {RATE_LIMIT_HINT}"


@pytest.mark.asyncio
async def test_doc_tab_export_names_and_creates_pdf() -> None:
    drive = _drive(docs_pdf_export.DOC_MIME_TYPE, name="Status Report")
    with (
        patch.object(
            docs_pdf_export, "resolve_doc_tab", AsyncMock(return_value="2026-11")
        ),
        patch("gdocs.docs_tools.fetch_pdf", AsyncMock(return_value=PDF)) as fetch,
    ):
        result = await _unwrap(export_doc_to_pdf)(
            service=drive,
            user_google_email="u@example.com",
            document_id="D",
            tab_id="t.2",
            folder_id="FOLDER",
        )
    assert _query(fetch.await_args.args[1])["tab"] == "t.2"
    body = drive.files().create.call_args.kwargs["body"]
    assert body == {
        "name": "Status Report - 2026-11.pdf",
        "mimeType": "application/pdf",
        "parents": ["FOLDER"],
    }
    assert "exported 'Status Report' (2026-11) to PDF" in result
    assert "saved to Drive as 'Status Report - 2026-11.pdf'" in result


@pytest.mark.asyncio
async def test_sheet_name_with_page_setup_exports_one_sheet() -> None:
    drive = _drive(docs_pdf_export.SHEET_MIME_TYPE, name="Timecard")
    with (
        patch.object(
            docs_pdf_export, "resolve_sheet", AsyncMock(return_value=(7, "2026-11"))
        ),
        patch("gdocs.docs_tools.fetch_pdf", AsyncMock(return_value=PDF)) as fetch,
    ):
        result = await _unwrap(export_doc_to_pdf)(
            service=drive,
            user_google_email="u@example.com",
            document_id="S",
            sheet_name="2026-11",
            page_setup={"size": "letter", "portrait": False},
            pdf_filename="Timecard 2026-11",
        )
    q = _query(fetch.await_args.args[1])
    assert (q["gid"], q["size"], q["portrait"]) == ("7", "letter", "false")
    assert "saved to Drive as 'Timecard 2026-11.pdf'" in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mime", [docs_pdf_export.DOC_MIME_TYPE, docs_pdf_export.SHEET_MIME_TYPE]
)
async def test_whole_file_export_still_uses_drive_api(mime: str) -> None:
    drive = _drive(mime, name="Doc")
    with (
        patch("gdocs.docs_tools.download_media_bytes", AsyncMock(return_value=PDF)),
        patch("gdocs.docs_tools.fetch_pdf", AsyncMock()) as fetch,
    ):
        result = await _unwrap(export_doc_to_pdf)(
            service=drive, user_google_email="u@example.com", document_id="D"
        )
    fetch.assert_not_awaited()
    assert result == (
        f"Successfully exported 'Doc' to PDF and saved to Drive as 'Doc_PDF.pdf' "
        f"(ID: NEW, {len(PDF)} bytes). PDF: https://drive/new | "
        "Original: https://docs.google.com/x"
    )


@pytest.mark.asyncio
async def test_page_setup_without_sheet_exports_every_sheet() -> None:
    drive = _drive(docs_pdf_export.SHEET_MIME_TYPE, name="Book")
    with (
        patch("gdocs.docs_tools.fetch_pdf", AsyncMock(return_value=PDF)) as fetch,
        patch.object(docs_pdf_export, "resolve_sheet", AsyncMock()) as resolve,
    ):
        result = await _unwrap(export_doc_to_pdf)(
            service=drive,
            user_google_email="u@example.com",
            document_id="S",
            page_setup={"portrait": False},
        )
    resolve.assert_not_awaited()
    assert _query(fetch.await_args.args[1]) == {"format": "pdf", "portrait": "false"}
    assert "saved to Drive as 'Book_PDF.pdf'" in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mime, kwargs, message",
    [
        (docs_pdf_export.SHEET_MIME_TYPE, {"tab_id": "t.1"}, "tab_id is for"),
        (docs_pdf_export.DOC_MIME_TYPE, {"gid": 1}, "are for Google Sheets"),
        (
            docs_pdf_export.SHEET_MIME_TYPE,
            {"gid": 1, "sheet_name": "a"},
            "not both",
        ),
    ],
)
async def test_parameters_checked_against_file_type(
    mime: str, kwargs: dict[str, Any], message: str
) -> None:
    with pytest.raises(UserInputError, match=message):
        await _unwrap(export_doc_to_pdf)(
            service=_drive(mime),
            user_google_email="u@example.com",
            document_id="X",
            **kwargs,
        )
