"""
PDF export of one Docs tab or Sheets sheet via the undocumented docs.google.com export URLs.
"""

import asyncio
import io
from typing import Annotated, Any, Literal, Optional
from urllib.parse import quote, urlencode

import httpx
from fastmcp.exceptions import ToolError
from googleapiclient.http import MediaIoBaseUpload
from pydantic import BeforeValidator, ConfigDict, with_config
from typing_extensions import TypedDict

from auth.google_auth import build_google_service
from core.file_limits import download_http_url_bytes
from core.utils import (
    GOOGLE_API_WRITE_RETRIES,
    RATE_LIMIT_HINT,
    UserInputError,
    _coerce_json_str_to_dict,
)
from gdocs.docs_structure import _iter_tabs

DOC_MIME_TYPE = "application/vnd.google-apps.document"
SHEET_MIME_TYPE = "application/vnd.google-apps.spreadsheet"

_FIT_SCALE = {"none": 1, "width": 2, "height": 3, "page": 4}
_RETRY_DELAY_SECONDS = 2.0


class PageMargins(TypedDict, total=False):
    """Sheets PDF margins in inches."""

    top: float
    bottom: float
    left: float
    right: float


@with_config(ConfigDict(extra="forbid"))
class SheetPageSetup(TypedDict, total=False):
    """Page setup for a Sheets PDF export. Omitted keys keep Google's default."""

    size: str
    portrait: bool
    fit: Literal["none", "width", "height", "page"]
    gridlines: bool
    sheet_names: bool
    print_title: bool
    page_numbers: bool
    range: str
    margins: PageMargins
    repeat_frozen_rows: bool


PageSetupArg = Annotated[SheetPageSetup, BeforeValidator(_coerce_json_str_to_dict)]


def _bool(value: bool) -> str:
    return "true" if value else "false"


def _credentials(drive_service: Any) -> Any:
    return drive_service._http.credentials


def build_doc_tab_export_url(document_id: str, tab_id: str) -> str:
    return (
        f"https://docs.google.com/document/d/{quote(document_id, safe='')}"
        f"/export?{urlencode({'format': 'pdf', 'tab': tab_id})}"
    )


def build_sheet_export_url(
    spreadsheet_id: str, gid: Optional[int], page_setup: Optional[SheetPageSetup]
) -> str:
    """Build the Sheets export URL; only options that were given are sent."""
    setup = page_setup or {}
    if setup.get("range") and gid is None:
        raise UserInputError("page_setup.range needs sheet_name or gid.")

    params: list[tuple[str, str]] = [("format", "pdf")]
    if gid is not None:
        params.append(("gid", str(gid)))
    if "size" in setup:
        params.append(("size", setup["size"].lower()))
    if "portrait" in setup:
        params.append(("portrait", _bool(setup["portrait"])))
    if "fit" in setup:
        params.append(("scale", str(_FIT_SCALE[setup["fit"]])))
    if "gridlines" in setup:
        params.append(("gridlines", _bool(setup["gridlines"])))
    if "sheet_names" in setup:
        params.append(("sheetnames", _bool(setup["sheet_names"])))
    if "print_title" in setup:
        params.append(("printtitle", _bool(setup["print_title"])))
    if "page_numbers" in setup:
        params.append(("pagenum", "CENTER" if setup["page_numbers"] else "UNDEFINED"))
    if setup.get("range"):
        params.append(("range", setup["range"]))
    for side, inches in setup.get("margins", {}).items():
        params.append((f"{side}_margin", str(float(inches))))
    if "repeat_frozen_rows" in setup:
        params.append(("fzr", _bool(setup["repeat_frozen_rows"])))
    return (
        f"https://docs.google.com/spreadsheets/d/{quote(spreadsheet_id, safe='')}"
        f"/export?{urlencode(params)}"
    )


async def resolve_doc_tab(drive_service: Any, document_id: str, tab_id: str) -> str:
    """Return the title of ``tab_id``.

    The export URL silently falls back to the first tab for an unknown ID.
    """
    docs = build_google_service("docs", "v1", _credentials(drive_service))
    try:
        doc = await asyncio.to_thread(
            docs.documents()
            .get(
                documentId=document_id,
                includeTabsContent=True,
                fields="tabs(tabProperties(tabId,title),childTabs)",
            )
            .execute
        )
    finally:
        docs.close()
    tabs = [t.get("tabProperties", {}) for t in _iter_tabs(doc.get("tabs", []))]
    for props in tabs:
        if props.get("tabId") == tab_id:
            return props.get("title") or tab_id
    listing = ", ".join(
        f"{p.get('tabId')} ({p.get('title', 'Untitled')})" for p in tabs
    )
    raise UserInputError(f"Tab '{tab_id}' not found. Tabs: {listing}.")


async def resolve_sheet(
    drive_service: Any,
    spreadsheet_id: str,
    sheet_name: Optional[str],
    gid: Optional[int],
) -> tuple[int, str]:
    """Return (gid, title) for the sheet named ``sheet_name`` or with ``gid``."""
    sheets_service = build_google_service("sheets", "v4", _credentials(drive_service))
    try:
        meta = await asyncio.to_thread(
            sheets_service.spreadsheets()
            .get(spreadsheetId=spreadsheet_id, fields="sheets.properties")
            .execute
        )
    finally:
        sheets_service.close()
    props = [s.get("properties", {}) for s in meta.get("sheets", [])]
    for p in props:
        if (sheet_name is not None and p.get("title") == sheet_name) or (
            gid is not None and p.get("sheetId") == gid
        ):
            return p.get("sheetId", 0), p.get("title", "")
    wanted = f"'{sheet_name}'" if sheet_name is not None else f"gid {gid}"
    listing = ", ".join(f"{p.get('title')} (gid {p.get('sheetId')})" for p in props)
    raise UserInputError(f"Sheet {wanted} not found. Sheets: {listing}.")


async def resolve_export_url(
    drive_service: Any,
    document_id: str,
    is_sheet: bool,
    tab_id: Optional[str],
    sheet_name: Optional[str],
    gid: Optional[int],
    page_setup: Optional[SheetPageSetup],
) -> tuple[Optional[str], Optional[str]]:
    """Return (export URL, tab or sheet title); (None, None) means export the whole file."""
    if is_sheet and tab_id:
        raise UserInputError(
            "tab_id is for Google Docs; use sheet_name or gid for a sheet."
        )
    if not is_sheet and (sheet_name is not None or gid is not None or page_setup):
        raise UserInputError("sheet_name, gid and page_setup are for Google Sheets.")
    if sheet_name is not None and gid is not None:
        raise UserInputError("Pass sheet_name or gid, not both.")

    if tab_id:
        title = await resolve_doc_tab(drive_service, document_id, tab_id)
        return build_doc_tab_export_url(document_id, tab_id), title
    title = None
    if sheet_name is not None or gid is not None:
        gid, title = await resolve_sheet(drive_service, document_id, sheet_name, gid)
    if gid is not None or page_setup:
        return build_sheet_export_url(document_id, gid, page_setup), title
    return None, None


async def fetch_pdf(drive_service: Any, url: str, file_name: str) -> bytes:
    """Download ``url`` with the caller's token, retrying once on 429 or 5xx.

    The body is checked, not the status: Google answers an auth problem with a
    200 HTML sign-in page.
    """
    token = _credentials(drive_service).token
    headers = {"Authorization": f"Bearer {token}"}
    for attempt in (1, 2):
        try:
            content = await download_http_url_bytes(
                url, headers=headers, file_name=file_name, kind="PDF export"
            )
            break
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if attempt == 1 and (status == 429 or 500 <= status <= 599):
                await asyncio.sleep(_RETRY_DELAY_SECONDS)
                continue
            if status == 429:
                raise ToolError(
                    f"PDF export failed: HTTP 429. {RATE_LIMIT_HINT}"
                ) from e
            raise UserInputError(
                f"PDF export failed: HTTP {status}, "
                f"{e.response.headers.get('content-type', 'no content type')}: "
                f"{(e.response.text or '')[:200]!r}"
            ) from e
    if not content.startswith(b"%PDF-"):
        raise UserInputError(
            "PDF export did not return a PDF (the export URL is undocumented and may "
            f"have changed, or access was refused). First bytes: {content[:200]!r}"
        )
    return content


async def save_pdf(
    drive_service: Any,
    content: bytes,
    pdf_filename: str,
    folder_id: Optional[str],
) -> dict[str, Any]:
    """Create the PDF in Drive."""
    media = MediaIoBaseUpload(
        io.BytesIO(content), mimetype="application/pdf", resumable=True
    )
    body = {"name": pdf_filename, "mimeType": "application/pdf"}
    if folder_id:
        body["parents"] = [folder_id]
    request = drive_service.files().create(
        body=body,
        media_body=media,
        fields="id, name, webViewLink, parents",
        supportsAllDrives=True,
    )
    return await asyncio.to_thread(
        request.execute, num_retries=GOOGLE_API_WRITE_RETRIES
    )
