"""
PDF export of a single Docs tab or Sheets sheet.

``files.export`` renders the whole file (every tab, every sheet) with default
page setup. The ``docs.google.com`` export URLs used here take a tab, a sheet
gid and page-setup options, but they are not part of a documented API, so
every response is checked and anything that is not a PDF is rejected.
"""

import asyncio
import io
import logging
from typing import Any, Optional
from urllib.parse import quote, urlencode

import httpx
from googleapiclient.http import MediaIoBaseUpload
from pypdf import PdfReader
from typing_extensions import TypedDict

from auth.google_auth import build_google_service
from core.file_limits import download_http_url_bytes
from core.utils import GOOGLE_API_WRITE_RETRIES, UserInputError
from gdrive.drive_helpers import escape_drive_query_value

logger = logging.getLogger(__name__)

DOC_MIME_TYPE = "application/vnd.google-apps.document"
SHEET_MIME_TYPE = "application/vnd.google-apps.spreadsheet"

_FIT_SCALE = {"none": 1, "width": 2, "height": 3, "page": 4}
_MARGIN_SIDES = ("top", "bottom", "left", "right")
_RETRY_DELAY_SECONDS = 2.0


class SheetPageSetup(TypedDict, total=False):
    """Page setup for a Sheets PDF export. Omitted keys keep Google's default."""

    size: str  # letter, legal, a4, a3, tabloid, ...
    portrait: bool
    fit: str  # width, height, page, none
    gridlines: bool
    sheet_names: bool
    print_title: bool
    page_numbers: bool
    range: str  # A1 range on the exported sheet, e.g. "A1:D29"
    margins: dict[str, float]  # inches: top, bottom, left, right
    repeat_frozen_rows: bool


def _iter_tabs(tabs: list[dict[str, Any]]):
    for tab in tabs:
        yield tab
        yield from _iter_tabs(tab.get("childTabs", []))


def _bool(value: bool) -> str:
    return "true" if value else "false"


def build_doc_tab_export_url(document_id: str, tab_id: str) -> str:
    return (
        f"https://docs.google.com/document/d/{quote(document_id, safe='')}"
        f"/export?{urlencode({'format': 'pdf', 'tab': tab_id})}"
    )


def build_sheet_export_url(
    spreadsheet_id: str, gid: Optional[int], page_setup: Optional[SheetPageSetup]
) -> str:
    """Build the Sheets export URL; only options that were given are sent."""
    setup = dict(page_setup or {})
    unknown = set(setup) - set(SheetPageSetup.__annotations__)
    if unknown:
        raise UserInputError(
            f"Unknown page_setup keys: {sorted(unknown)}. "
            f"Valid keys: {sorted(SheetPageSetup.__annotations__)}."
        )
    if setup.get("range") and gid is None:
        raise UserInputError("page_setup.range needs sheet_name or gid.")

    params: list[tuple[str, str]] = [("format", "pdf")]
    if gid is not None:
        params.append(("gid", str(gid)))
    if "size" in setup:
        params.append(("size", str(setup["size"]).lower()))
    if "portrait" in setup:
        params.append(("portrait", _bool(setup["portrait"])))
    if "fit" in setup:
        fit = str(setup["fit"]).lower()
        if fit not in _FIT_SCALE:
            raise UserInputError(
                f"page_setup.fit must be one of {sorted(_FIT_SCALE)}, got '{fit}'."
            )
        params.append(("scale", str(_FIT_SCALE[fit])))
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
    margins = setup.get("margins") or {}
    unknown_sides = set(margins) - set(_MARGIN_SIDES)
    if unknown_sides:
        raise UserInputError(
            f"page_setup.margins takes {list(_MARGIN_SIDES)}, got {sorted(unknown_sides)}."
        )
    for side in _MARGIN_SIDES:
        if side in margins:
            params.append((f"{side}_margin", str(float(margins[side]))))
    if "repeat_frozen_rows" in setup:
        params.append(("fzr", _bool(setup["repeat_frozen_rows"])))
    return (
        f"https://docs.google.com/spreadsheets/d/{quote(spreadsheet_id, safe='')}"
        f"/export?{urlencode(params)}"
    )


def _credentials(drive_service):
    return drive_service._http.credentials


async def resolve_doc_tab(drive_service, document_id: str, tab_id: str) -> str:
    """Return the title of ``tab_id``, or raise listing the document's tabs.

    The export URL silently falls back to the first tab for an unknown ID, so
    the tab is checked through the Docs API first.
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
    drive_service, spreadsheet_id: str, sheet_name: Optional[str], gid: Optional[int]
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


async def fetch_pdf(drive_service, url: str, file_name: str) -> bytes:
    """Download ``url`` with the caller's token and insist on a PDF back.

    On an auth problem Google answers 200 with an HTML sign-in page, so the
    body is checked rather than the status. One retry on 429 or any 5xx.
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
            raise UserInputError(
                f"PDF export failed: HTTP {e.response.status_code}, "
                f"{e.response.headers.get('content-type', 'no content type')}: "
                f"{(e.response.text or '')[:200]!r}"
            ) from e
    if not content.startswith(b"%PDF-"):
        raise UserInputError(
            "PDF export did not return a PDF (the export URL is undocumented and may "
            f"have changed, or access was refused). First bytes: {content[:200]!r}"
        )
    return content


def count_pdf_pages(content: bytes) -> Optional[int]:
    try:
        return len(PdfReader(io.BytesIO(content)).pages)
    except Exception as e:  # informational only; the PDF is still saved
        logger.warning(f"[export_doc_to_pdf] Could not count PDF pages: {e}")
        return None


async def find_existing_pdf(
    drive_service, pdf_filename: str, folder_id: Optional[str]
) -> Optional[str]:
    """ID of a PDF named ``pdf_filename`` in the folder (root when omitted)."""
    query = (
        f"name = '{escape_drive_query_value(pdf_filename)}' "
        f"and '{escape_drive_query_value(folder_id or 'root')}' in parents "
        "and mimeType = 'application/pdf' and trashed = false"
    )
    # Drive may return a short or empty page with more to come, so follow
    # nextPageToken until the search ends or a second match turns up.
    files: list[dict] = []
    page_token = None
    while True:
        result = await asyncio.to_thread(
            drive_service.files()
            .list(
                q=query,
                fields="nextPageToken, files(id)",
                pageSize=2,
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute
        )
        files.extend(result.get("files", []))
        page_token = result.get("nextPageToken")
        if len(files) > 1 or not page_token:
            break
    if len(files) > 1:
        raise UserInputError(
            f"More than one '{pdf_filename}' in the folder; replace_existing "
            "cannot tell which to overwrite."
        )
    return files[0]["id"] if files else None


async def save_pdf(
    drive_service,
    content: bytes,
    pdf_filename: str,
    folder_id: Optional[str],
    existing_id: Optional[str],
) -> dict:
    """Create the PDF in Drive, or replace the content of ``existing_id``."""
    media = MediaIoBaseUpload(
        io.BytesIO(content), mimetype="application/pdf", resumable=True
    )
    fields = "id, name, webViewLink, parents"
    if existing_id:
        request = drive_service.files().update(
            fileId=existing_id,
            media_body=media,
            fields=fields,
            supportsAllDrives=True,
        )
    else:
        body = {"name": pdf_filename, "mimeType": "application/pdf"}
        if folder_id:
            body["parents"] = [folder_id]
        request = drive_service.files().create(
            body=body, media_body=media, fields=fields, supportsAllDrives=True
        )
    return await asyncio.to_thread(
        request.execute, num_retries=GOOGLE_API_WRITE_RETRIES
    )
