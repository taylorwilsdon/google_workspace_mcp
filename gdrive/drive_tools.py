"""
Google Drive MCP Tools

This module provides MCP tools for interacting with Google Drive API.
"""

import asyncio
import base64
import json
import logging
import io

from typing import Optional, List, Dict, Any
from tempfile import NamedTemporaryFile, SpooledTemporaryFile
from urllib.parse import quote, urlparse
from urllib.request import url2pathname
from pathlib import Path

from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload

from fastmcp.tools import ToolResult
from mcp.types import (
    BlobResourceContents,
    EmbeddedResource,
    ImageContent,
    TextContent,
    ToolAnnotations,
)

from auth.service_decorator import require_google_service
from auth.oauth_config import is_stateless_mode
from core.attachment_storage import get_attachment_storage, get_attachment_url
from core.file_limits import (
    FileTooLargeError,
    PagedContentCache,
    download_media_bytes,
    ensure_within_file_size_limit,
    get_max_content_chars,
    get_max_file_bytes,
    get_paged_content_cache_bytes,
    get_stateless_inline_max_bytes,
    page_content_text,
)
from core.gcs_attachment_storage import gcs_files_enabled
from core.utils import (
    GOOGLE_API_WRITE_RETRIES,
    IMAGE_MIME_TYPES,
    INLINE_IMAGE_MIME_TYPES,
    SVG_MIME_TYPE,
    hide_local_file_args,
    hide_remote_only_args,
    local_file_access_enabled,
    encode_image_content,
    image_content_from_bytes,
    sniff_inline_image_mime_type,
    svg_content,
    OfficeXmlExtractionError,
    NotARegularFileError,
    OfficeXmlTooLargeError,
    UserInputError,
    extract_office_xml_text,
    extract_pdf_text,
    handle_http_errors,
    open_validated_file,
)
from core.server import server
from core.telemetry import record_degraded_failure
from core.config import get_transport_mode
from gdrive.drive_helpers import (
    DRIVE_QUERY_PATTERNS,
    FOLDER_MIME_TYPE,
    GOOGLE_APPS_MIME_PREFIX,
    GOOGLE_DOCS_IMPORT_FORMATS,
    GOOGLE_DOCS_MIME_TYPE,
    GOOGLE_DRAWINGS_MIME_TYPE,
    GOOGLE_SHEETS_IMPORT_FORMATS,
    GOOGLE_SHEETS_MIME_TYPE,
    GOOGLE_SLIDES_IMPORT_FORMATS,
    GOOGLE_SLIDES_MIME_TYPE,
    CONTENT_UPDATE_MODES,
    SHORTCUT_MIME_TYPE,
    UPLOAD_CHUNK_SIZE_BYTES,
    _create_drive_folder_impl,
    _create_drive_shortcut_impl,
    _decode_base64_upload,
    _download_file_bytes,
    _download_file_to_temp,
    download_drive_revision_to_temp,
    _get_content_update_lock,
    _import_with_conversion,
    _list_shared_drives_impl,
    _media_request,
    _resolve_import_media,
    _splice_content,
    _stream_url_with_validation,
    _use_resumable_upload,
    build_drive_list_params,
    check_public_link_permission,
    flag_incomplete_search,
    list_all_permissions,
    derive_shared_state,
    drawing_export_target,
    escape_drive_query_value,
    format_permission_info,
    get_drive_image_url,
    has_explicit_trashed_clause,
    initiate_resumable_upload_session,
    list_drive_file_revisions_data,
    native_replace_format_map,
    normalize_drive_query_v2_compat,
    reject_sources_with_upload_url,
    resolve_drive_item,
    resolve_file_type_mime,
    resolve_folder_id,
    resumable_upload_result,
    upload_url_hint,
    upload_url_not_offered_error,
    validate_expiration_time,
    validate_share_role,
    validate_share_type,
    validate_shortcut_request,
)

logger = logging.getLogger(__name__)

_paged_content_cache = PagedContentCache(ttl_seconds=600)


def _stateless_too_large_message(
    file_name: str,
    file_id: str,
    size_bytes: Optional[int],
    mime_type: Optional[str],
    limit: int,
    *,
    revision_id: Optional[str] = None,
    revision_modified_time: Optional[str] = None,
) -> str:
    """Explain why a stateless-mode download was not returned inline."""
    lines = [f"File: {file_name}", f"File ID: {file_id}"]
    if revision_id:
        lines.append(
            f"Revision: {revision_id} ({revision_modified_time or 'modified time unavailable'})"
        )
    lines.extend(
        [
            f"Size: {size_bytes / 1024:.1f} KB ({size_bytes} bytes)"
            if size_bytes is not None
            else f"Size: exceeds {limit} bytes (exact size unavailable)",
            f"MIME Type: {mime_type or 'unavailable'}",
            "",
            "Not returned: stateless mode has no file storage, and this file "
            f"exceeds the inline limit of {limit} bytes "
            "(WORKSPACE_MCP_STATELESS_INLINE_MAX_BYTES, or "
            "WORKSPACE_MCP_MAX_FILE_BYTES if lower). Use "
            "get_drive_file_content for its text, or raise the limit.",
        ]
    )
    return "\n".join(lines)


def _stateless_inline_disabled_message(
    file_name: str,
    file_id: str,
    mime_type: Optional[str],
    *,
    revision_id: Optional[str] = None,
    revision_modified_time: Optional[str] = None,
) -> str:
    """Explain that stateless-mode downloads are not returned inline at all."""
    lines = [f"File: {file_name}", f"File ID: {file_id}"]
    if revision_id:
        lines.append(
            f"Revision: {revision_id} ({revision_modified_time or 'modified time unavailable'})"
        )
    lines.extend(
        [
            f"MIME Type: {mime_type if mime_type is not None else 'unavailable'}",
            "",
            "Not returned: stateless mode has no file storage, and inline "
            "returns are disabled (WORKSPACE_MCP_STATELESS_INLINE_MAX_BYTES=0). "
            "Use get_drive_file_content for its text, or raise the limit.",
        ]
    )
    return "\n".join(lines)


@server.tool(
    title="Search Drive Files",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@handle_http_errors("search_drive_files", is_read_only=True, service_type="drive")
@require_google_service("drive", "drive_read")
async def search_drive_files(
    service,
    user_google_email: str,
    query: str,
    page_size: int = 10,
    page_token: Optional[str] = None,
    drive_id: Optional[str] = None,
    include_items_from_all_drives: bool = True,
    corpora: Optional[str] = None,
    file_type: Optional[str] = None,
    detailed: bool = True,
    order_by: Optional[str] = None,
    include_trashed: bool = False,
) -> str:
    """
    Searches for files and folders within a user's Google Drive, including shared drives.

    Args:
        user_google_email (str): The user's Google email address. Required.
        query (str): The search query string. Supports Google Drive search operators.
                     NOTE: Owner-based queries ('user@example.com' in owners) DO NOT WORK in Shared Drives
                     because files are owned by the shared drive itself, not individual users.
                     For recent files by a specific user in Shared Drives, search by modifiedTime
                     and use order_by='modifiedTime desc' instead.
        page_size (int): The maximum number of files to return. Defaults to 10.
        page_token (Optional[str]): Page token from a previous response's nextPageToken to retrieve the next page of results.
        drive_id (Optional[str]): ID of the shared drive to search. If None, behavior depends on `corpora` and `include_items_from_all_drives`.
        include_items_from_all_drives (bool): Whether shared drive items should be included in results. Defaults to True. This is effective when not specifying a `drive_id`.
        corpora (Optional[str]): Bodies of items to query (e.g., 'user', 'domain', 'drive', 'allDrives').
                                 If 'drive_id' is specified and 'corpora' is None, it defaults to 'drive'.
                                 Otherwise it defaults to 'allDrives' when `include_items_from_all_drives` is True.
                                 Pass 'user' to search only My Drive and files shared with the user.
        file_type (Optional[str]): Restrict results to a specific file type. Accepts a friendly
                                   name ('folder', 'document'/'doc', 'spreadsheet'/'sheet',
                                   'presentation'/'slides', 'form', 'drawing', 'pdf', 'shortcut',
                                   'script', 'site', 'jam'/'jamboard') or any raw MIME type
                                   string (e.g. 'application/pdf'). Defaults to None (all types).
        detailed (bool): Whether to include size, modified time, and link in results. Defaults to True.
        order_by (Optional[str]): Sort order. Comma-separated list of sort keys with optional 'desc' modifier.
                                  Valid keys: 'createdTime', 'folder', 'modifiedByMeTime', 'modifiedTime',
                                  'name', 'name_natural', 'quotaBytesUsed', 'recency', 'sharedWithMeTime',
                                  'starred', 'viewedByMeTime'. Example: 'modifiedTime desc' or 'folder,modifiedTime desc,name'.
                                  Defaults to None (Drive API default ordering).
        include_trashed (bool): Whether to include files in the trash. Defaults to False, matching
                                the Drive web UI and `list_drive_items`. Ignored when `query` already
                                contains its own `trashed` clause (`=` or `!=`), which always wins.

    Returns:
        str: A formatted list of found files/folders with their details (ID, name, type, and optionally size, modified time, link).
             Includes a nextPageToken line when more results are available.
    """
    logger.info(
        f"[search_drive_files] Invoked. Email: '{user_google_email}', query_len={len(query)}, "
        f"file_type: '{file_type}', include_trashed: {include_trashed}"
    )

    # Check if the query looks like a structured Drive query or free text
    # Look for Drive API operators and structured query patterns
    is_structured_query = any(pattern.search(query) for pattern in DRIVE_QUERY_PATTERNS)

    if is_structured_query:
        final_query = normalize_drive_query_v2_compat(query)
        if final_query != query:
            logger.info(
                "[search_drive_files] Normalized v2 query field names to v3 equivalents"
            )
        logger.debug(f"[search_drive_files] Using structured query: '{final_query}'")
    else:
        # For free text queries, wrap in fullText contains
        escaped_query = escape_drive_query_value(query)
        final_query = f"fullText contains '{escaped_query}'"
        logger.debug(
            f"[search_drive_files] Reformatting free text query '{query}' to '{final_query}'"
        )

    # Drive's files.list returns trashed items unless told otherwise. Hide them by
    # default so search agrees with list_drive_items and the Drive web UI, but never
    # override an explicit trashed clause the caller wrote themselves.
    if not include_trashed and not has_explicit_trashed_clause(final_query):
        final_query = f"({final_query}) and trashed=false"
        logger.info(
            "[search_drive_files] Excluding trashed items (include_trashed=False)"
        )

    if file_type is not None:
        mime = resolve_file_type_mime(file_type)
        final_query = f"({final_query}) and mimeType = '{mime}'"
        logger.info(f"[search_drive_files] Added mimeType filter: '{mime}'")

    list_params = build_drive_list_params(
        query=final_query,
        page_size=page_size,
        drive_id=drive_id,
        include_items_from_all_drives=include_items_from_all_drives,
        corpora=corpora,
        page_token=page_token,
        detailed=detailed,
        include_permissions=detailed,
        order_by=order_by,
    )

    results = await asyncio.to_thread(service.files().list(**list_params).execute)
    files = results.get("files", [])
    next_token = results.get("nextPageToken")
    if not files and not next_token:
        return flag_incomplete_search(f"No files found for '{query}'.", results)

    header = f"Found {len(files)} files for {user_google_email} matching '{query}':"
    formatted_files_text_parts = [header]
    for item in files:
        if detailed:
            size_str = f", Size: {item.get('size', 'N/A')}" if "size" in item else ""
            created_str = (
                f", Created: {item['createdTime']}" if item.get("createdTime") else ""
            )
            # Last modifying user (not available for all files)
            lmu = item.get("lastModifyingUser")
            if lmu:
                lmu_name = lmu.get("displayName", "")
                lmu_email = lmu.get("emailAddress", "")
                if lmu_name and lmu_email:
                    last_edited_by_str = f", Last Edited By: {lmu_name} <{lmu_email}>"
                elif lmu_name:
                    last_edited_by_str = f", Last Edited By: {lmu_name}"
                elif lmu_email:
                    last_edited_by_str = f", Last Edited By: {lmu_email}"
                else:
                    last_edited_by_str = ""
            else:
                last_edited_by_str = ""
            # Anyone-with-link permission role (reader/commenter/writer)
            anyone_role_str = ""
            for perm in item.get("permissions", []):
                if perm.get("type") == "anyone":
                    anyone_role_str = (
                        f", Anyone with link: {perm.get('role', 'unknown')}"
                    )
                    break
            # TODO: "Created By" (original file creator) is not included here.
            # For Shared Drive files the `owners` field is always empty — the drive
            # owns the file.  True creator attribution requires fetching revision 1
            # via files/{id}/revisions and reading its lastModifyingUser.  That adds
            # one API call per file and should be a separate follow-up.
            formatted_files_text_parts.append(
                f'- Name: "{item["name"]}" (ID: {item["id"]}, Type: {item["mimeType"]}{size_str}'
                f"{created_str}, Modified: {item.get('modifiedTime', 'N/A')}"
                f"{last_edited_by_str}{anyone_role_str})"
                f" Link: {item.get('webViewLink', '#')}"
            )
        else:
            formatted_files_text_parts.append(
                f'- Name: "{item["name"]}" (ID: {item["id"]}, Type: {item["mimeType"]})'
            )
    if next_token:
        formatted_files_text_parts.append(f"nextPageToken: {next_token}")
    return flag_incomplete_search("\n".join(formatted_files_text_parts), results)


async def _read_drive_file_body(
    service,
    file_id: str,
    file_metadata: Dict[str, Any],
    export_mime_type: Optional[str],
    max_chars: Optional[int],
    *,
    file_content_bytes: Optional[bytes] = None,
) -> tuple[str, List[ImageContent], bool]:
    """Download and extract a Drive file; return its text, attached images, and
    whether the text is pageable. Raises FileTooLargeError over a size limit.

    file_content_bytes may supply an already acquired payload, such as a
    historical revision, without requesting the current file body.
    """
    mime_type = file_metadata.get("mimeType", "")
    parse_mime_type = mime_type
    file_name = file_metadata.get("name", "Unknown File")
    web_view_link = file_metadata.get("webViewLink", "#")

    if file_content_bytes is None:
        # Declared Drive size is only meaningful for binary downloads (not exports).
        if not export_mime_type:
            ensure_within_file_size_limit(
                file_metadata.get("size"),
                file_name=file_name,
                file_id=file_id,
                web_view_link=web_view_link,
            )

        request_obj = _media_request(service, file_id, export_mime_type)
        file_content_bytes = await download_media_bytes(
            request_obj,
            file_name=file_name,
            file_id=file_id,
            web_view_link=web_view_link,
        )

    # Attempt Office XML extraction only for actual Office XML files
    office_mime_types = {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }

    images: List[ImageContent] = []
    paged = True
    if parse_mime_type in office_mime_types:
        # Offload Office XML extraction to a thread to avoid blocking the event loop
        try:
            office_text = await asyncio.to_thread(
                extract_office_xml_text, file_content_bytes, parse_mime_type
            )
        except OfficeXmlTooLargeError as e:
            # Not damaged, and not to be retried as raw text: say what happened.
            office_text = f"[Could not read '{parse_mime_type}' file - {e}]"
        except OfficeXmlExtractionError as e:
            office_text = (
                f"[Could not read '{parse_mime_type}' file - it appears damaged or is "
                f"not a valid Office document: {e}]"
            )
        if office_text:
            body_text = office_text
        else:
            # Fallback: try UTF-8; otherwise flag binary
            try:
                body_text = file_content_bytes.decode("utf-8")
            except UnicodeDecodeError:
                body_text = (
                    f"[Binary or unsupported text encoding for mimeType '{parse_mime_type}' - "
                    f"{len(file_content_bytes)} bytes]"
                )
    elif parse_mime_type == "application/pdf":
        # Offload PDF text extraction to a thread to avoid blocking the event loop
        pdf_text = await asyncio.to_thread(extract_pdf_text, file_content_bytes)
        if pdf_text:
            body_text = pdf_text
        else:
            body_text = (
                f"[Could not extract text from PDF ({len(file_content_bytes)} bytes) "
                f"- the file may be scanned/image-only. "
                f"Use get_drive_file_download_url to get a direct download link instead.]"
            )
    elif parse_mime_type in INLINE_IMAGE_MIME_TYPES and (
        inline_mime_type := sniff_inline_image_mime_type(file_content_bytes)
    ):
        images.append(image_content_from_bytes(file_content_bytes, inline_mime_type))
        body_text = (
            f"[Image attached as image content - {len(file_content_bytes)} bytes]"
        )
        paged = False
    elif parse_mime_type == SVG_MIME_TYPE:
        svg = svg_content(file_content_bytes)
        if svg is not None:
            body_text = svg.markup
            images.extend(svg.images)
        else:
            body_text = (
                f"[SVG is not UTF-8 text (it may be a compressed .svgz) - "
                f"{len(file_content_bytes)} bytes. "
                f"Use get_drive_file_download_url to get the file instead.]"
            )
    elif parse_mime_type in IMAGE_MIME_TYPES:
        body_text = encode_image_content(file_content_bytes, parse_mime_type)
        paged = False
        if max_chars is not None and len(body_text) > max_chars:
            body_text = (
                f"[Image is {len(file_content_bytes):,} bytes, {len(body_text):,} "
                f"characters as base64, over the default page size of "
                f"{max_chars:,} (set by WORKSPACE_MCP_MAX_CONTENT_CHARS). Pass "
                f"full_content=True to get it anyway, or use "
                f"get_drive_file_download_url to get the file instead.]"
            )
    else:
        # For non-Office files (including Google native files), try UTF-8 decode directly
        try:
            body_text = file_content_bytes.decode("utf-8")
        except UnicodeDecodeError:
            body_text = (
                f"[Binary or unsupported text encoding for mimeType '{parse_mime_type}' - "
                f"{len(file_content_bytes)} bytes]"
            )

    return body_text, images, paged


@server.tool(
    title="Get Drive File Content",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@handle_http_errors("get_drive_file_content", is_read_only=True, service_type="drive")
@require_google_service("drive", "drive_read")
async def get_drive_file_content(
    service,
    user_google_email: str,
    file_id: str,
    offset: int = 0,
    full_content: bool = False,
    revision_id: Optional[str] = None,
) -> str:
    """
    Retrieves the content of a specific Google Drive file by ID, supporting files in shared drives.

    • Native Google Docs, Sheets, Slides → exported as text / CSV.
    • Office files (.docx, .xlsx, .pptx) → unzipped & parsed with std-lib to
      extract readable text.
    • PDFs → text extracted with pypdf when possible; scanned/image-only PDFs
      fall back to a download hint.
    • Images (PNG, JPEG, GIF, WebP) → returned as MCP image content after the
      metadata header. SVG → returned as its markup; raster images it embeds
      as base64 are attached as image content, numbered to match their place
      in the markup. BMP and TIFF → base64 text, or a download hint when over
      the default page size.
    • Any other file → downloaded; tries UTF-8 decode, else notes binary.
    • Historical revisions → pass revision_id from list_drive_items(resource_type="revisions", file_id=...).

    Args:
        user_google_email: The user’s Google email address.
        file_id: Drive file ID.
        offset: Character offset to read on from after a truncated result.
        full_content: Return all content from offset onward in one call
            instead of a page of the default size.
        revision_id: Optional nonblank historical revision ID to read instead of the current file.
            Keep the same revision ID when reading subsequent pages by offset.

    Returns:
        str: The file content as plain text with a metadata header that carries
        the current file's version or the selected historical revision and its
        modification time. If the current version changes between pages,
        restart from offset=0. For images, a ToolResult with that text followed
        by the image as image content.
    """
    if revision_id is not None:
        revision_id = revision_id.strip()
        if not revision_id:
            raise UserInputError("revision_id cannot be blank.")

    logger.info(
        f"[get_drive_file_content] Invoked. File ID: '{file_id}', Revision: {revision_id}"
    )
    if offset < 0:
        raise UserInputError(f"offset must be >= 0, got {offset}.")

    resolved_file_id, file_metadata = await resolve_drive_item(
        service,
        file_id,
        extra_fields="name, webViewLink, size, version, capabilities(canDownload)",
    )
    file_id = resolved_file_id
    mime_type = file_metadata.get("mimeType", "")
    file_name = file_metadata.get("name", "Unknown File")
    web_view_link = file_metadata.get("webViewLink", "#")
    export_mime_type = {
        "application/vnd.google-apps.document": "text/plain",
        "application/vnd.google-apps.spreadsheet": "text/csv",
        "application/vnd.google-apps.presentation": "text/plain",
    }.get(mime_type)

    max_chars = None if full_content else get_max_content_chars()
    version = file_metadata.get("version")
    revision_modified_time = None
    response_mime_type = mime_type

    if revision_id:
        revision_path = None
        max_bytes = get_max_file_bytes()
        try:
            revision_download = await download_drive_revision_to_temp(
                service,
                file_id,
                revision_id,
                max_bytes=max_bytes,
                for_content=True,
            )
            revision_path = revision_download["path"]
            ensure_within_file_size_limit(
                revision_path.stat().st_size,
                file_name=file_name,
                file_id=file_id,
                web_view_link=web_view_link,
                max_bytes=max_bytes,
            )
            file_content_bytes = await asyncio.to_thread(revision_path.read_bytes)
            response_mime_type = revision_download["output_mime_type"]
            revision_modified_time = revision_download["revision_modified_time"]
        except FileTooLargeError as e:
            return str(e)
        finally:
            if revision_path is not None:
                revision_path.unlink(missing_ok=True)

        revision_metadata = dict(file_metadata)
        revision_metadata["mimeType"] = response_mime_type
        body_text, images, paged = await _read_drive_file_body(
            service,
            file_id,
            revision_metadata,
            None,
            max_chars,
            file_content_bytes=file_content_bytes,
        )
    else:
        # Policy and DLP download restrictions can change without a new version.
        can_download = (file_metadata.get("capabilities") or {}).get("canDownload")
        cache_bytes = get_paged_content_cache_bytes()
        cache_key = (
            (user_google_email.lower(), file_id, version, export_mime_type)
            if cache_bytes
            and user_google_email
            and version is not None
            and can_download is True
            and not is_stateless_mode()
            else None
        )
        cached = _paged_content_cache.get(cache_key) if cache_key and offset else None
        if cached is not None:
            logger.debug(
                "[get_drive_file_content] Reading on from kept text of %s", file_id
            )
            body_text, images, paged = cached, [], True
        else:
            try:
                body_text, images, paged = await _read_drive_file_body(
                    service, file_id, file_metadata, export_mime_type, max_chars
                )
            except FileTooLargeError as e:
                return str(e)
            truncated = max_chars is not None and len(body_text) > max_chars
            if paged and (truncated or offset) and version is not None:
                current = await asyncio.to_thread(
                    service.files()
                    .get(fileId=file_id, fields="version", supportsAllDrives=True)
                    .execute
                )
                if current.get("version") != version:
                    return (
                        f'File "{file_name}" (ID: {file_id}) changed while it was '
                        f"being read. Call again with offset=0 to read the current "
                        f"version from the start."
                    )
            if cache_key and paged and truncated:
                _paged_content_cache.put(cache_key, body_text, max_bytes=cache_bytes)

    if paged:
        body_text = page_content_text(
            body_text,
            offset=offset,
            max_chars=max_chars,
            alternative=", or pass full_content=True for the whole file",
        )
        if offset:
            images = []

    # Assemble response
    revision_line = (
        f"Revision: {revision_id} ({revision_modified_time or 'modified time unavailable'})\n"
        if revision_id
        else ""
    )
    version_text = (
        f", Version: {version}" if version is not None and not revision_id else ""
    )
    header = (
        f'File: "{file_name}" (ID: {file_id}, Type: {response_mime_type}{version_text})\n'
        f"{revision_line}"
        f"Link: {web_view_link}\n\n--- CONTENT ---\n"
    )
    if images:
        # structured_content mirrors the plain-string result so clients that
        # validate against the tool's output schema still get a string.
        text = header + body_text
        return ToolResult(
            content=[TextContent(type="text", text=text), *images],
            structured_content={"result": text},
        )
    return header + body_text


@server.tool(
    title="Get Drive File Download URL",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@handle_http_errors(
    "get_drive_file_download_url", is_read_only=True, service_type="drive"
)
@require_google_service("drive", "drive_read")
async def get_drive_file_download_url(
    service,
    user_google_email: str,
    file_id: str,
    export_format: Optional[str] = None,
    revision_id: Optional[str] = None,
) -> str:
    """
    Downloads a Google Drive file and saves it to local disk.

    In stdio mode, returns the local file path for direct access.
    In HTTP mode, returns a temporary download URL (valid for 1 hour).
    In stateless mode (no file storage), returns the file itself as an embedded
    resource, up to WORKSPACE_MCP_STATELESS_INLINE_MAX_BYTES (default 10 MiB,
    and never more than WORKSPACE_MCP_MAX_FILE_BYTES when that is set).

    For Google native files (Docs, Sheets, Slides, Drawings), exports to a useful format:
    - Google Docs -> PDF (default) or DOCX if export_format='docx'
    - Google Sheets -> XLSX (default), PDF if export_format='pdf', or CSV if export_format='csv'
    - Google Slides -> PDF (default) or PPTX if export_format='pptx'
    - Google Drawings -> PNG (default), or PDF, JPG or SVG if export_format='pdf', 'jpg' or 'svg'

    For other files, downloads the original file format.
    Pass revision_id to download a Drive-visible historical revision.

    Args:
        user_google_email: The user's Google email address. Required.
        file_id: The Google Drive file ID to download.
        export_format: Optional export format for Google native files.
                      Options: 'pdf', 'docx', 'xlsx', 'csv', 'pptx', 'png', 'jpg', 'svg'.
                      If not specified, uses sensible defaults (PDF for Docs/Slides, XLSX for Sheets,
                      PNG for Drawings).
                      For Sheets: supports 'csv', 'pdf', or 'xlsx' (default).
        revision_id: Optional nonblank revision ID from list_drive_items(resource_type="revisions", file_id=...).

    Returns:
        str: File metadata with either a local file path or download URL. In
        stateless mode the same text comes back as a ToolResult that also
        embeds the file; the annotation stays str so the advertised output
        schema is unchanged.
    """
    if revision_id is not None:
        revision_id = revision_id.strip()
        if not revision_id:
            raise UserInputError("revision_id cannot be blank.")

    logger.info(
        f"[get_drive_file_download_url] Invoked. File ID: '{file_id}', "
        f"Export format: {export_format}, Revision: {revision_id}"
    )

    # Resolve shortcuts and get file metadata
    resolved_file_id, file_metadata = await resolve_drive_item(
        service,
        file_id,
        extra_fields="name, webViewLink, mimeType, size",
    )
    file_id = resolved_file_id
    mime_type = file_metadata.get("mimeType", "")
    file_name = file_metadata.get("name", "Unknown File")

    # Determine export format for Google native files
    export_mime_type = None
    output_filename = file_name
    output_mime_type = mime_type

    if not revision_id and mime_type == "application/vnd.google-apps.document":
        # Google Docs
        if export_format == "docx":
            export_mime_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            output_mime_type = export_mime_type
            if not output_filename.endswith(".docx"):
                output_filename = f"{Path(output_filename).stem}.docx"
        else:
            # Default to PDF
            export_mime_type = "application/pdf"
            output_mime_type = export_mime_type
            if not output_filename.endswith(".pdf"):
                output_filename = f"{Path(output_filename).stem}.pdf"

    elif not revision_id and mime_type == "application/vnd.google-apps.spreadsheet":
        # Google Sheets
        if export_format == "csv":
            export_mime_type = "text/csv"
            output_mime_type = export_mime_type
            if not output_filename.endswith(".csv"):
                output_filename = f"{Path(output_filename).stem}.csv"
        elif export_format == "pdf":
            export_mime_type = "application/pdf"
            output_mime_type = export_mime_type
            if not output_filename.endswith(".pdf"):
                output_filename = f"{Path(output_filename).stem}.pdf"
        else:
            # Default to XLSX
            export_mime_type = (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
            output_mime_type = export_mime_type
            if not output_filename.endswith(".xlsx"):
                output_filename = f"{Path(output_filename).stem}.xlsx"

    elif not revision_id and mime_type == "application/vnd.google-apps.presentation":
        # Google Slides
        if export_format == "pptx":
            export_mime_type = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
            output_mime_type = export_mime_type
            if not output_filename.endswith(".pptx"):
                output_filename = f"{Path(output_filename).stem}.pptx"
        else:
            # Default to PDF
            export_mime_type = "application/pdf"
            output_mime_type = export_mime_type
            if not output_filename.endswith(".pdf"):
                output_filename = f"{Path(output_filename).stem}.pdf"

    elif not revision_id and mime_type == GOOGLE_DRAWINGS_MIME_TYPE:
        # Google Drawings
        extension, export_mime_type = drawing_export_target(export_format)
        output_mime_type = export_mime_type
        if not output_filename.endswith(f".{extension}"):
            output_filename = f"{output_filename}.{extension}"

    revision_modified_time = None

    # Stateless mode has no attachment storage to hand out a URL from, so the
    # file itself goes back as an embedded resource, up to inline_max_bytes.
    # GCS staging supplies that storage, so the file goes there instead.
    inline_max_bytes = (
        get_stateless_inline_max_bytes()
        if is_stateless_mode() and not gcs_files_enabled()
        else None
    )
    if inline_max_bytes == 0:
        return _stateless_inline_disabled_message(
            file_name,
            file_id,
            None if revision_id else output_mime_type,
            revision_id=revision_id,
            revision_modified_time=revision_modified_time,
        )
    # Drive's declared size is the download size only for binary files; an
    # export's size is unknown until it has been downloaded.
    declared_size = int(file_metadata.get("size") or 0) if not revision_id else 0
    if (
        inline_max_bytes is not None
        and not revision_id
        and not export_mime_type
        and declared_size > inline_max_bytes
    ):
        return _stateless_too_large_message(
            file_name, file_id, declared_size, output_mime_type, inline_max_bytes
        )

    # Stream the download straight to disk. Outside the capped stateless inline
    # return, the payload is never held in memory as a whole.
    if revision_id:
        try:
            revision_download = await download_drive_revision_to_temp(
                service,
                file_id,
                revision_id,
                export_format=export_format,
                max_bytes=inline_max_bytes,
            )
        except FileTooLargeError:
            if inline_max_bytes is None:
                raise
            # Revision metadata is returned only after a successful download.
            return _stateless_too_large_message(
                file_name,
                file_id,
                None,
                None,
                inline_max_bytes,
                revision_id=revision_id,
            )
        file_id = revision_download["file_id"]
        file_name = revision_download["file_name"]
        output_filename = revision_download["output_filename"]
        output_mime_type = revision_download["output_mime_type"]
        export_mime_type = revision_download.get("export_mime_type")
        revision_modified_time = revision_download["revision_modified_time"]
        tmp_path = revision_download["path"]
    else:
        tmp_path = await _download_file_to_temp(service, file_id, export_mime_type)
    try:
        size_bytes = tmp_path.stat().st_size
    except BaseException:
        if revision_id:
            tmp_path.unlink(missing_ok=True)
        raise
    size_kb = size_bytes / 1024 if size_bytes else 0

    if inline_max_bytes is not None:
        try:
            if size_bytes > inline_max_bytes:
                return _stateless_too_large_message(
                    file_name,
                    file_id,
                    size_bytes,
                    output_mime_type,
                    inline_max_bytes,
                    revision_id=revision_id,
                    revision_modified_time=revision_modified_time,
                )
            with tmp_path.open("rb") as fh:
                payload = fh.read()
        finally:
            tmp_path.unlink(missing_ok=True)
        summary_lines = [
            "File downloaded successfully!",
            f"File: {file_name}",
            f"File ID: {file_id}",
        ]
        if revision_id:
            summary_lines.append(
                f"Revision: {revision_id} ({revision_modified_time or 'modified time unavailable'})"
            )
        summary_lines.extend(
            [
                f"Size: {size_kb:.1f} KB ({size_bytes} bytes)",
                f"MIME Type: {output_mime_type}",
                "\nStateless mode: the file is attached to this result as an "
                f"embedded resource ({output_filename}).",
            ]
        )
        summary = "\n".join(summary_lines)
        if export_mime_type:
            summary += (
                f"\n\nNote: Google native file exported to {output_mime_type} format."
            )
        logger.info(
            f"[get_drive_file_download_url] Returned {size_kb:.1f} KB inline (stateless mode)"
        )
        return ToolResult(
            content=[
                TextContent(type="text", text=summary),
                EmbeddedResource(
                    type="resource",
                    resource=BlobResourceContents(
                        uri=f"gdrive://{file_id}/{quote(output_filename)}",
                        mimeType=output_mime_type or "application/octet-stream",
                        blob=base64.b64encode(payload).decode("ascii"),
                    ),
                ),
            ],
            structured_content={"result": summary},
        )

    # Move the download into attachment storage and return its path/URL
    try:
        storage = get_attachment_storage()
        # shutil.move falls back to a full streamed copy when the temp dir and
        # the storage dir are on different mounts, which for a multi-gigabyte
        # download would block the event loop for the length of that copy.
        result = await asyncio.to_thread(
            storage.save_attachment_from_path,
            src_path=str(tmp_path),
            filename=output_filename,
            mime_type=output_mime_type,
        )

        result_lines = [
            "File downloaded successfully!",
            f"File: {file_name}",
            f"File ID: {file_id}",
            f"Size: {size_kb:.1f} KB ({size_bytes} bytes)",
            f"MIME Type: {output_mime_type}",
        ]

        if revision_id:
            result_lines.insert(
                3,
                f"Revision: {revision_id} ({revision_modified_time or 'modified time unavailable'})",
            )

        if get_transport_mode() == "stdio":
            result_lines.append(f"\n📎 Saved to: {result.path}")
            result_lines.append(
                "\nThe file has been saved to disk and can be accessed directly via the file path."
            )
        else:
            download_url = await asyncio.to_thread(get_attachment_url, result.file_id)
            result_lines.append(f"\n📎 Download URL: {download_url}")
            result_lines.append("\nThe file will expire after 1 hour.")

        if export_mime_type:
            result_lines.append(
                f"\nNote: Google native file exported to {output_mime_type} format."
            )

        logger.info(
            f"[get_drive_file_download_url] Successfully saved {size_kb:.1f} KB file to {result.path}"
        )
        return "\n".join(result_lines)

    except asyncio.CancelledError:
        if revision_id:
            tmp_path.unlink(missing_ok=True)
        raise
    except Exception as e:
        # save_attachment_from_path consumes tmp_path on success only; if it
        # raised before the move completed the temp file is still ours to drop.
        tmp_path.unlink(missing_ok=True)
        logger.error(f"[get_drive_file_download_url] Failed to save file: {e}")
        record_degraded_failure(e)
        error_message = (
            f"Error: Failed to save file for download.\n"
            f"File was downloaded successfully ({size_kb:.1f} KB) but could not be saved.\n\n"
            f"Error details: {str(e)}"
        )
        if revision_id:
            error_message = error_message.replace(
                "\n\nError details:",
                f"\n\nRevision: {revision_id} "
                f"({revision_modified_time or 'modified time unavailable'})\n"
                "Error details:",
                1,
            )
        return error_message


@server.tool(
    title="List Drive Items",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@handle_http_errors("list_drive_items", is_read_only=True, service_type="drive")
@require_google_service("drive", "drive_read")
async def list_drive_items(
    service,
    user_google_email: str,
    folder_id: str = "root",
    page_size: int = 100,
    page_token: Optional[str] = None,
    drive_id: Optional[str] = None,
    include_items_from_all_drives: bool = True,
    corpora: Optional[str] = None,
    file_type: Optional[str] = None,
    detailed: bool = True,
    order_by: Optional[str] = None,
    resource_type: str = "items",
    query: Optional[str] = None,
    include_organizers: bool = False,
    file_id: Optional[str] = None,
) -> str:
    """
    Lists files/folders, shared drive containers, or a file's revision history.
    If `drive_id` is specified, lists items within that shared drive. `folder_id` is then relative to that drive (or use drive_id as folder_id for root).
    If `drive_id` is not specified, lists items from user's "My Drive" and accessible shared drives (if `include_items_from_all_drives` is True).
    Set `resource_type` to "shared_drives" to list shared drive containers instead of folder contents.
    Set `resource_type` to "revisions" and provide `file_id` to list one page of
    Drive-visible revision history. Use a returned revision ID with
    get_drive_file_content or get_drive_file_download_url to preview that version.
    Google can compact or omit older revisions, so this is not a complete audit log.

    Args:
        user_google_email (str): The user's Google email address. Required.
        folder_id (str): The ID of the Google Drive folder. Defaults to 'root'. For a shared drive, this can be the shared drive's ID to list its root, or a folder ID within that shared drive.
        page_size (int): The maximum number of items to return. Defaults to 100.
                         For resource_type="revisions", must be between 1 and 1000.
        page_token (Optional[str]): Page token from a previous response's nextPageToken
                                   (next_page_token for revisions) to retrieve the next page.
        drive_id (Optional[str]): ID of the shared drive. If provided, the listing is scoped to this drive.
        include_items_from_all_drives (bool): Whether items from all accessible shared drives should be included if `drive_id` is not set. Defaults to True.
        corpora (Optional[str]): Corpus to query ('user', 'drive', 'allDrives'). If `drive_id` is set and `corpora` is None, 'drive' is used. If None and no `drive_id`, 'allDrives' is used when `include_items_from_all_drives` is True.
        file_type (Optional[str]): Restrict results to a specific file type. Accepts a friendly
                                   name ('folder', 'document'/'doc', 'spreadsheet'/'sheet',
                                   'presentation'/'slides', 'form', 'drawing', 'pdf', 'shortcut',
                                   'script', 'site', 'jam'/'jamboard') or any raw MIME type
                                   string (e.g. 'application/pdf'). Defaults to None (all types).
        detailed (bool): Whether to include size, modified time, and link in results. Defaults to True.
        order_by (Optional[str]): Sort order. Comma-separated list of sort keys with optional 'desc' modifier.
                                  Valid keys: 'createdTime', 'folder', 'modifiedByMeTime', 'modifiedTime',
                                  'name', 'name_natural', 'quotaBytesUsed', 'recency', 'sharedWithMeTime',
                                  'starred', 'viewedByMeTime'. Example: 'modifiedTime desc' or 'folder,modifiedTime desc,name'.
                                  Defaults to None (Drive API default ordering).
        resource_type (str): What to list. Use "items" for folder contents or
                             "shared_drives" for shared drive containers, or "revisions"
                             for a file's revision history. Defaults to "items".
        query (Optional[str]): Shared drive query used only when resource_type="shared_drives",
                               e.g. "name contains 'Engineering'".
        include_organizers (bool): When resource_type="shared_drives", include principals
                                   with the organizer role. This costs one extra permissions.list
                                   API call per shared drive returned. Defaults to False.
        file_id (Optional[str]): Drive file ID or shortcut. Required only with
                                 resource_type="revisions". Folder, search, sorting, shared
                                 drive and detailed-output options do not apply to revisions.

    Returns:
        str: A formatted list of files/folders in the specified folder or shared drives.
             Includes a nextPageToken line when more results are available.
             Revisions return a JSON string with file metadata, revision IDs, timestamps,
             editor information, MIME/size and retention metadata, download_available,
             next_page_token, and a history_scope caveat.
    """
    logger.info(
        f"[list_drive_items] Invoked. Email: '{user_google_email}', Folder ID: '{folder_id}', "
        f"File Type: '{file_type}', Resource Type: '{resource_type}'"
    )

    normalized_resource_type = resource_type.lower().strip()
    if file_id is not None and normalized_resource_type != "revisions":
        raise UserInputError(
            "file_id is only supported when resource_type='revisions'."
        )
    if normalized_resource_type == "revisions":
        if not file_id or not file_id.strip():
            raise UserInputError("file_id is required when resource_type='revisions'.")
        revisions = await list_drive_file_revisions_data(
            service,
            file_id,
            page_size=page_size,
            page_token=page_token,
        )
        return json.dumps(revisions, ensure_ascii=False)
    if normalized_resource_type == "shared_drives":
        return await _list_shared_drives_impl(
            service=service,
            user_google_email=user_google_email,
            page_size=page_size,
            page_token=page_token,
            query=query,
            include_organizers=include_organizers,
        )
    if normalized_resource_type != "items":
        raise ValueError(
            "resource_type must be 'items', 'shared_drives', or 'revisions'"
        )

    resolved_folder_id = await resolve_folder_id(service, folder_id)
    final_query = f"'{resolved_folder_id}' in parents and trashed=false"

    if file_type is not None:
        mime = resolve_file_type_mime(file_type)
        final_query = f"({final_query}) and mimeType = '{mime}'"
        logger.info(f"[list_drive_items] Added mimeType filter: '{mime}'")

    list_params = build_drive_list_params(
        query=final_query,
        page_size=page_size,
        drive_id=drive_id,
        include_items_from_all_drives=include_items_from_all_drives,
        corpora=corpora,
        page_token=page_token,
        detailed=detailed,
        order_by=order_by,
    )

    results = await asyncio.to_thread(service.files().list(**list_params).execute)
    files = results.get("files", [])
    next_token = results.get("nextPageToken")
    if not files and not next_token:
        return flag_incomplete_search(
            f"No items found in folder '{folder_id}'.", results
        )

    header = (
        f"Found {len(files)} items in folder '{folder_id}' for {user_google_email}:"
    )
    formatted_items_text_parts = [header]
    for item in files:
        if detailed:
            size_str = f", Size: {item.get('size', 'N/A')}" if "size" in item else ""
            drive_id_str = (
                f", Drive ID: {item['driveId']}" if item.get("driveId") else ""
            )
            created_str = (
                f", Created: {item['createdTime']}" if item.get("createdTime") else ""
            )
            lmu = item.get("lastModifyingUser")
            if lmu:
                lmu_name = lmu.get("displayName", "")
                lmu_email = lmu.get("emailAddress", "")
                if lmu_name and lmu_email:
                    last_edited_by_str = f", Last Edited By: {lmu_name} <{lmu_email}>"
                elif lmu_name:
                    last_edited_by_str = f", Last Edited By: {lmu_name}"
                elif lmu_email:
                    last_edited_by_str = f", Last Edited By: {lmu_email}"
                else:
                    last_edited_by_str = ""
            else:
                last_edited_by_str = ""
            formatted_items_text_parts.append(
                f'- Name: "{item["name"]}" (ID: {item["id"]}, Type: {item["mimeType"]}{size_str}'
                f"{created_str}, Modified: {item.get('modifiedTime', 'N/A')}"
                f"{last_edited_by_str}{drive_id_str})"
                f" Link: {item.get('webViewLink', '#')}"
            )
        else:
            formatted_items_text_parts.append(
                f'- Name: "{item["name"]}" (ID: {item["id"]}, Type: {item["mimeType"]})'
            )
    if next_token:
        formatted_items_text_parts.append(f"nextPageToken: {next_token}")
    return flag_incomplete_search("\n".join(formatted_items_text_parts), results)


@server.tool(
    title="Create Drive Folder",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@handle_http_errors("create_drive_folder", service_type="drive")
@require_google_service("drive", "drive_file")
async def create_drive_folder(
    service,
    user_google_email: str,
    folder_name: str,
    parent_folder_id: str = "root",
) -> str:
    """
    Creates a new folder in Google Drive, supporting creation within shared drives.

    Args:
        user_google_email (str): The user's Google email address. Required.
        folder_name (str): The name for the new folder.
        parent_folder_id (str): The ID of the parent folder. Defaults to 'root'.
            For shared drives, use a folder ID within that shared drive.

    Returns:
        str: Confirmation message with folder name, ID, and link.
    """
    logger.info(
        f"[create_drive_folder] Invoked. Email: '{user_google_email}', Folder: '{folder_name}', Parent: '{parent_folder_id}'"
    )
    return await _create_drive_folder_impl(
        service, user_google_email, folder_name, parent_folder_id
    )


@server.tool(
    title="Create Drive File",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@hide_remote_only_args("return_upload_url")
@handle_http_errors("create_drive_file", service_type="drive")
@require_google_service("drive", "drive_file")
async def create_drive_file(
    service,
    user_google_email: str,
    file_name: str,
    content: Optional[str] = None,  # Now explicitly Optional
    folder_id: str = "root",
    mime_type: Optional[str] = None,
    fileUrl: Optional[str] = None,  # Now explicitly Optional
    base64_content: Optional[str] = None,
    content_mime_type: Optional[str] = None,
    base64_sha256: Optional[str] = None,
    return_upload_url: bool = False,
    shortcut_target_id: Optional[str] = None,
) -> str:
    """
    Creates a new file in Google Drive, supporting creation within shared drives.
    Accepts direct text content, inline base64 bytes, or a fileUrl to fetch content from.
    Where local file access is disabled it can instead return an upload URL for the
    caller to PUT file bytes to. With shortcut_target_id it creates a Drive shortcut
    to an existing file or folder instead.
    This stores the supplied bytes without converting them to Google Docs, Sheets, or
    Slides. Use the matching import_to_google_* tool for Google-native conversion.

    Args:
        user_google_email (str): The user's Google email address. Required.
        file_name (str): The name for the new file.
        content (Optional[str]): If provided, the content to write to the file.
        folder_id (str): The ID of the parent folder. Defaults to 'root'. For shared drives, this must be a folder ID within the shared drive.
        mime_type (Optional[str]): The MIME type of the file. Defaults to 'text/plain'; required with return_upload_url.
        fileUrl (Optional[str]): If provided, fetches the file content from this URL. Supports http:// and https://; file:// only where local file access is enabled. Where it is disabled, files on the caller's machine go through an upload URL instead (see the upload-URL parameter, if offered).
        base64_content (Optional[str]): Standard base64-encoded file bytes.
        content_mime_type (Optional[str]): MIME type for base64_content uploads.
        base64_sha256 (Optional[str]): Expected SHA-256 of decoded base64_content. Recommended for binary payload integrity checks.
        return_upload_url (bool): Return a Google resumable-upload session URL for a new file of mime_type instead of creating it from inline content; the caller PUTs the bytes there directly (no Authorization header). Preferred for large or binary files. Not combinable with other content sources. Offered only where local file access is disabled.
        shortcut_target_id (Optional[str]): ID of an existing file or folder. Creates a shortcut named file_name in folder_id that points to it, so the item shows up in a second folder without being copied. Not combinable with content sources; mime_type may be omitted.

    Returns:
        str: Confirmation message of the successful file creation with file link,
            or the resumable upload URL.
    """
    logger.info(
        f"[create_drive_file] Invoked. Email: '{user_google_email}', "
        f"file_name_len={len(file_name) if file_name else 0}, Folder ID: {folder_id}, "
        f"has_fileUrl={bool(fileUrl)}, return_upload_url={return_upload_url}, "
        f"shortcut_target_id={shortcut_target_id}"
    )
    logger.debug(f"[create_drive_file] File Name: {file_name}")

    if mime_type is not None:
        mime_type = mime_type.strip().lower()
    if content_mime_type is not None:
        content_mime_type = content_mime_type.strip().lower()

    if shortcut_target_id is not None:
        validate_shortcut_request(
            shortcut_target_id,
            mime_type=mime_type,
            content=content,
            fileUrl=fileUrl,
            base64_content=base64_content,
            content_mime_type=content_mime_type,
            base64_sha256=base64_sha256,
            return_upload_url=return_upload_url,
        )
        return await _create_drive_shortcut_impl(
            service,
            user_google_email,
            file_name,
            shortcut_target_id.strip(),
            folder_id,
        )

    if return_upload_url:
        if local_file_access_enabled():
            raise upload_url_not_offered_error(("fileUrl", "content", "base64_content"))
        reject_sources_with_upload_url(
            "creates the file",
            content=content,
            fileUrl=fileUrl,
            base64_content=base64_content,
            content_mime_type=content_mime_type,
            base64_sha256=base64_sha256,
        )
        if not mime_type:
            raise ValueError(
                "return_upload_url requires mime_type: the MIME type of the bytes "
                "to be uploaded."
            )
        if mime_type == FOLDER_MIME_TYPE:
            raise ValueError("return_upload_url is not applicable to folders.")
        if mime_type.startswith(GOOGLE_APPS_MIME_PREFIX):
            raise ValueError(
                "Google-native files cannot be created from uploaded bytes with "
                "create_drive_file. Use import_to_google_doc, "
                "import_to_google_sheets, or import_to_google_slides so Drive receives "
                "separate source and target MIME types."
            )
        upload_url = await initiate_resumable_upload_session(
            service,
            upload_mime_type=mime_type,
            file_metadata={
                "name": file_name,
                "parents": [await resolve_folder_id(service, folder_id)],
                "mimeType": mime_type,
            },
        )
        logger.info("[create_drive_file] Returned resumable upload URL.")
        return resumable_upload_result(
            f"Resumable upload session created for new file '{file_name}' "
            f"(folder '{folder_id}', for {user_google_email}).",
            upload_url,
            mime_type,
        )

    mime_type = mime_type or "text/plain"
    if mime_type == SHORTCUT_MIME_TYPE:
        raise ValueError(
            "Creating a shortcut requires shortcut_target_id: the ID of the file "
            "or folder the shortcut points to."
        )
    has_existing_content_source = content is not None or bool(fileUrl)
    if (
        not has_existing_content_source
        and base64_content is None
        and mime_type != FOLDER_MIME_TYPE
    ):
        raise ValueError(
            "You must provide one of 'content', 'fileUrl', or 'base64_content'."
        )
    if base64_content is not None and has_existing_content_source:
        raise ValueError("'base64_content' cannot be used with 'content' or 'fileUrl'.")
    if content_mime_type is not None and base64_content is None:
        raise ValueError("'content_mime_type' can only be used with 'base64_content'.")
    if base64_content is not None and not content_mime_type:
        raise ValueError("'content_mime_type' is required when using 'base64_content'.")
    if base64_sha256 is not None and base64_content is None:
        raise ValueError("'base64_sha256' can only be used with 'base64_content'.")
    if base64_content is not None and (
        mime_type.startswith(GOOGLE_APPS_MIME_PREFIX)
        or content_mime_type.startswith(GOOGLE_APPS_MIME_PREFIX)
    ):
        raise ValueError(
            "Google-native files cannot be created from inline binary bytes with "
            "create_drive_file. Use import_to_google_doc, import_to_google_sheets, "
            "or import_to_google_slides so Drive receives separate source and target "
            "MIME types."
        )

    if mime_type == FOLDER_MIME_TYPE:
        if base64_content is not None or content is not None or bool(fileUrl):
            raise ValueError(
                "Folders cannot contain file content. Remove 'content', "
                "'base64_content', and 'fileUrl' when creating a folder, "
                "or use a different mime_type."
            )
        return await _create_drive_folder_impl(
            service, user_google_email, file_name, folder_id
        )

    file_data = None
    if base64_content is not None:
        file_data = _decode_base64_upload(
            base64_content,
            tool_name="create_drive_file",
            mime_type=content_mime_type,
            expected_sha256=base64_sha256,
        )

    resolved_folder_id = await resolve_folder_id(service, folder_id)

    file_metadata = {
        "name": file_name,
        "parents": [resolved_folder_id],
        "mimeType": mime_type,
    }

    if base64_content is not None:
        file_metadata["mimeType"] = content_mime_type
        media = MediaIoBaseUpload(
            io.BytesIO(file_data),
            mimetype=content_mime_type,
            resumable=_use_resumable_upload(len(file_data)),
            chunksize=UPLOAD_CHUNK_SIZE_BYTES,
        )

        created_file = await asyncio.to_thread(
            service.files()
            .create(
                body=file_metadata,
                media_body=media,
                fields="id, name, webViewLink",
                supportsAllDrives=True,
            )
            .execute,
            num_retries=GOOGLE_API_WRITE_RETRIES,
        )
    # Prefer fileUrl if both legacy sources are provided.
    elif fileUrl:
        logger.info("[create_drive_file] Fetching file from provided URL")

        # Check if this is a file:// URL
        parsed_url = urlparse(fileUrl)
        if parsed_url.scheme == "file":
            if not local_file_access_enabled():
                raise UserInputError(
                    "Local file access is disabled on this server: file paths "
                    "resolve on the server's filesystem, not the caller's. "
                    "Provide the file by http(s) URL or as inline content "
                    f"instead. {upload_url_hint('mime_type')}"
                )

            # Handle file:// URL - read from local filesystem
            logger.info(
                "[create_drive_file] Detected file:// URL, reading from local filesystem"
            )
            transport_mode = get_transport_mode()
            running_streamable = transport_mode == "streamable-http"
            if running_streamable:
                logger.warning(
                    "[create_drive_file] file:// URL requested while server runs in streamable-http mode. Ensure the file path is accessible to the server (e.g., Docker volume) or use an HTTP(S) URL."
                )

            # Convert file:// URL to a cross-platform local path
            raw_path = parsed_url.path or ""
            netloc = parsed_url.netloc
            if netloc and netloc.lower() != "localhost":
                raw_path = f"//{netloc}{raw_path}"
            file_path = url2pathname(raw_path)

            # Validate path safety and verify file exists
            try:
                handle = open_validated_file(file_path)
            except NotARegularFileError:
                extra = (
                    " In streamable-http/Docker deployments, mount the file into the container or provide an HTTP(S) URL."
                    if running_streamable
                    else ""
                )
                raise Exception(f"Local path is not a file.{extra}") from None
            except (OSError, ValueError) as exc:
                raise ValueError(
                    f"Local file could not be accessed ({type(exc).__name__})."
                ) from None

            logger.info("[create_drive_file] Reading local file")

            # Read file and upload
            with handle:
                try:
                    file_data = await asyncio.to_thread(handle.read)
                except OSError as exc:
                    raise OSError(
                        f"Failed to read local file ({type(exc).__name__})."
                    ) from None
            total_bytes = len(file_data)
            logger.info(f"[create_drive_file] Read {total_bytes} bytes from local file")

            media = MediaIoBaseUpload(
                io.BytesIO(file_data),
                mimetype=mime_type,
                resumable=True,
                chunksize=UPLOAD_CHUNK_SIZE_BYTES,
            )

            logger.info("[create_drive_file] Starting upload to Google Drive...")
            created_file = await asyncio.to_thread(
                service.files()
                .create(
                    body=file_metadata,
                    media_body=media,
                    fields="id, name, webViewLink",
                    supportsAllDrives=True,
                )
                .execute,
                num_retries=GOOGLE_API_WRITE_RETRIES,
            )
        # Handle HTTP/HTTPS URLs
        elif parsed_url.scheme in ("http", "https"):
            # when running in stateless mode, deployment may not have access to local file system
            if is_stateless_mode():
                with SpooledTemporaryFile(max_size=UPLOAD_CHUNK_SIZE_BYTES) as spool:

                    async def _write_spool(chunk: bytes) -> None:
                        await asyncio.to_thread(spool.write, chunk)

                    _total, content_type = await _stream_url_with_validation(
                        fileUrl, _write_spool, upload_type_param="mime_type"
                    )
                    await asyncio.to_thread(spool.seek, 0)

                    # Try to get MIME type from Content-Type header
                    if content_type and content_type != "application/octet-stream":
                        mime_type = content_type
                        file_metadata["mimeType"] = content_type
                        logger.info(
                            f"[create_drive_file] Using MIME type from Content-Type header: {content_type}"
                        )

                    media = MediaIoBaseUpload(
                        spool,
                        mimetype=mime_type,
                        resumable=True,
                        chunksize=UPLOAD_CHUNK_SIZE_BYTES,
                    )

                    created_file = await asyncio.to_thread(
                        service.files()
                        .create(
                            body=file_metadata,
                            media_body=media,
                            fields="id, name, webViewLink",
                            supportsAllDrives=True,
                        )
                        .execute,
                        num_retries=GOOGLE_API_WRITE_RETRIES,
                    )
            else:
                # Stream download to temp file with SSRF protection, then upload
                with NamedTemporaryFile() as temp_file:

                    async def _write_chunk(chunk: bytes) -> None:
                        await asyncio.to_thread(temp_file.write, chunk)

                    total_bytes, content_type = await _stream_url_with_validation(
                        fileUrl, _write_chunk, upload_type_param="mime_type"
                    )

                    logger.info(
                        f"[create_drive_file] Downloaded {total_bytes} bytes "
                        f"from URL before upload."
                    )

                    if content_type and content_type != "application/octet-stream":
                        mime_type = content_type
                        file_metadata["mimeType"] = mime_type
                        logger.info(
                            f"[create_drive_file] Using MIME type from "
                            f"Content-Type header: {mime_type}"
                        )

                    # Reset file pointer to beginning for upload
                    temp_file.seek(0)

                    media = MediaIoBaseUpload(
                        temp_file,
                        mimetype=mime_type,
                        resumable=True,
                        chunksize=UPLOAD_CHUNK_SIZE_BYTES,
                    )

                    logger.info(
                        "[create_drive_file] Starting upload to Google Drive..."
                    )
                    created_file = await asyncio.to_thread(
                        service.files()
                        .create(
                            body=file_metadata,
                            media_body=media,
                            fields="id, name, webViewLink",
                            supportsAllDrives=True,
                        )
                        .execute,
                        num_retries=GOOGLE_API_WRITE_RETRIES,
                    )
        else:
            if not parsed_url.scheme:
                raise Exception(
                    "fileUrl is missing a URL scheme. Use file://, http://, or https://."
                )
            raise Exception(
                f"Unsupported URL scheme '{parsed_url.scheme}'. Only file://, http://, and https:// are supported."
            )
    elif content is not None:
        file_data = content.encode("utf-8")
        media = io.BytesIO(file_data)

        created_file = await asyncio.to_thread(
            service.files()
            .create(
                body=file_metadata,
                media_body=MediaIoBaseUpload(media, mimetype=mime_type, resumable=True),
                fields="id, name, webViewLink",
                supportsAllDrives=True,
            )
            .execute,
            num_retries=GOOGLE_API_WRITE_RETRIES,
        )

    link = created_file.get("webViewLink", "No link available")
    confirmation_message = f"Successfully created file '{created_file.get('name', file_name)}' (ID: {created_file.get('id', 'N/A')}) in folder '{folder_id}' for {user_google_email}. Link: {link}"
    logger.info(f"Successfully created file. Link: {link}")
    return confirmation_message


@server.tool(
    title="Import to Google Doc",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@hide_local_file_args("file_path")
@hide_remote_only_args("return_upload_url")
@handle_http_errors("import_to_google_doc", service_type="drive")
@require_google_service("drive", "drive_file")
async def import_to_google_doc(
    service,
    user_google_email: str,
    file_name: str,
    content: Optional[str] = None,
    file_path: Optional[str] = None,
    file_url: Optional[str] = None,
    source_format: Optional[str] = None,
    folder_id: str = "root",
    base64_content: Optional[str] = None,
    base64_sha256: Optional[str] = None,
    return_upload_url: bool = False,
) -> str:
    """
    Imports a file (Markdown, DOCX, TXT, HTML, RTF, ODT) into Google Docs format with automatic conversion.

    Google Drive automatically converts the source file to native Google Docs format,
    preserving formatting like headings, lists, bold, italic, etc.
    Binary sources may be passed directly as base64_content. On a local server a
    file on disk can also be passed by path (preferred for batch operations, so
    callers do not need to load full file contents into their context).

    Args:
        user_google_email (str): The user's Google email address. Required.
        file_name (str): The name for the new Google Doc; the extension is dropped from the title. Without 'source_format', its extension also sets the format of 'content' or 'base64_content' (e.g. 'Notes.md' so Markdown tables are not imported as plain text).
        content (Optional[str]): Text content for text-based formats. Use only for short snippets or content already in memory.
        file_path (Optional[str]): Local file path or file:// URL for any supported format (MD, TXT, HTML, DOCX, ODT, RTF). Appropriate for larger files than content, but file_path may still load the file into memory or perform non-streaming reads. Avoid very large files that could exceed memory or time limits; use streaming/chunked uploads or an alternative API for huge files.
        file_url (Optional[str]): Remote URL to fetch the file from (http/https).
        source_format (Optional[str]): Source format hint ('md', 'markdown', 'docx', 'txt', 'html', 'rtf', 'odt').
                                       Auto-detected from file_name extension if not provided.
        folder_id (str): The ID of the parent folder. Defaults to 'root'.
        base64_content (Optional[str]): Standard base64-encoded bytes for a binary source such as DOCX or ODT.
        base64_sha256 (Optional[str]): Expected SHA-256 of decoded base64_content. Recommended for binary payload integrity checks.
        return_upload_url (bool): Return a Google resumable-upload session URL instead of ingesting the source here; the caller PUTs the source bytes there directly (no Authorization header) and Drive converts them. Requires source_format; not combinable with other content sources. Offered only where local file access is disabled.

    Returns:
        str: Confirmation message with the new Google Doc link, or the resumable upload URL.

    Examples:
        # Import a markdown file from disk (preferred for batch operations)
        import_to_google_doc(file_name="My Doc.md", file_path="/path/to/my-doc.md", source_format="md")

        # Import markdown content directly
        import_to_google_doc(file_name="My Doc.md", content="# Title\\n\\nHello **world**")

        # Import a local DOCX file
        import_to_google_doc(file_name="Report", file_path="/path/to/report.docx")

        # Import from URL
        import_to_google_doc(file_name="Remote Doc", file_url="https://example.com/doc.md")

        # Get an upload URL and PUT a DOCX to it directly (hosted servers, large files)
        import_to_google_doc(file_name="Report", source_format="docx", return_upload_url=True)
    """
    return await _import_with_conversion(
        service,
        tool_name="import_to_google_doc",
        target_label="Google Doc",
        id_label="Document ID",
        target_mime_type=GOOGLE_DOCS_MIME_TYPE,
        format_map=GOOGLE_DOCS_IMPORT_FORMATS,
        user_google_email=user_google_email,
        file_name=file_name,
        content=content,
        file_path=file_path,
        file_url=file_url,
        source_format=source_format,
        folder_id=folder_id,
        base64_content=base64_content,
        base64_sha256=base64_sha256,
        return_upload_url=return_upload_url,
    )


@server.tool(
    title="Import to Google Slides",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@hide_local_file_args("file_path")
@hide_remote_only_args("return_upload_url")
@handle_http_errors("import_to_google_slides", service_type="drive")
@require_google_service("drive", "drive_file")
async def import_to_google_slides(
    service,
    user_google_email: str,
    file_name: str,
    file_path: Optional[str] = None,
    file_url: Optional[str] = None,
    source_format: Optional[str] = None,
    folder_id: str = "root",
    base64_content: Optional[str] = None,
    base64_sha256: Optional[str] = None,
    return_upload_url: bool = False,
) -> str:
    """
    Imports a presentation (PPTX, PPT, ODP) into Google Slides format with automatic conversion.

    Google Drive automatically converts the source presentation to native Google Slides format,
    preserving slides, layouts, text, and images.
    Binary sources may be passed directly as base64_content. On a local server a
    file on disk can also be passed by path (preferred for batch operations, so
    callers do not need to load full file contents into their context).

    Args:
        user_google_email (str): The user's Google email address. Required.
        file_name (str): The name for the new Google Slides presentation; the extension is dropped from the title. Without 'source_format', its extension also sets the format of 'base64_content' (e.g. 'Deck.pptx').
        file_path (Optional[str]): Local file path or file:// URL for any supported format (PPTX, PPT, ODP). Appropriate for larger files than content, but file_path may still load the file into memory or perform non-streaming reads. Avoid very large files that could exceed memory or time limits; use streaming/chunked uploads or an alternative API for huge files.
        file_url (Optional[str]): Remote URL to fetch the presentation from (http/https).
        source_format (Optional[str]): Source format hint ('pptx', 'ppt', 'odp').
                                       Auto-detected from file_name extension if not provided.
        folder_id (str): The ID of the parent folder. Defaults to 'root'.
        base64_content (Optional[str]): Standard base64-encoded bytes for a PPTX or ODP source.
        base64_sha256 (Optional[str]): Expected SHA-256 of decoded base64_content. Recommended for binary payload integrity checks.
        return_upload_url (bool): Return a Google resumable-upload session URL instead of ingesting the source here; the caller PUTs the source bytes there directly (no Authorization header) and Drive converts them. Requires source_format; not combinable with other content sources. Offered only where local file access is disabled.

    Returns:
        str: Confirmation message with the new Google Slides link, or the resumable upload URL.

    Examples:
        # Import a local PowerPoint file (preferred for batch operations)
        import_to_google_slides(file_name="Deck", file_path="/path/to/deck.pptx")

        # Import from URL
        import_to_google_slides(file_name="Remote Deck", file_url="https://example.com/deck.pptx")

        # Get an upload URL and PUT a PPTX to it directly (hosted servers, large files)
        import_to_google_slides(file_name="Deck", source_format="pptx", return_upload_url=True)
    """
    return await _import_with_conversion(
        service,
        tool_name="import_to_google_slides",
        target_label="Google Slides presentation",
        id_label="Presentation ID",
        target_mime_type=GOOGLE_SLIDES_MIME_TYPE,
        format_map=GOOGLE_SLIDES_IMPORT_FORMATS,
        user_google_email=user_google_email,
        file_name=file_name,
        content=None,
        file_path=file_path,
        file_url=file_url,
        source_format=source_format,
        folder_id=folder_id,
        base64_content=base64_content,
        base64_sha256=base64_sha256,
        inline_params=("base64_content",),
        return_upload_url=return_upload_url,
    )


@server.tool(
    title="Import to Google Sheets",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@hide_local_file_args("file_path")
@hide_remote_only_args("return_upload_url")
@handle_http_errors("import_to_google_sheets", service_type="drive")
@require_google_service("drive", "drive_file")
async def import_to_google_sheets(
    service,
    user_google_email: str,
    file_name: str,
    content: Optional[str] = None,
    file_path: Optional[str] = None,
    file_url: Optional[str] = None,
    source_format: Optional[str] = None,
    folder_id: str = "root",
    base64_content: Optional[str] = None,
    base64_sha256: Optional[str] = None,
    return_upload_url: bool = False,
) -> str:
    """
    Imports a spreadsheet (XLSX, XLS, ODS, CSV, TSV) into Google Sheets format with automatic conversion.

    Google Drive automatically converts the source spreadsheet to native Google Sheets format,
    preserving rows, columns, sheets, and values.
    Binary sources may be passed directly as base64_content. On a local server a
    file on disk can also be passed by path (preferred for batch operations, so
    callers do not need to load full file contents into their context).

    Args:
        user_google_email (str): The user's Google email address. Required.
        file_name (str): The name for the new Google Sheets spreadsheet; the extension is dropped from the title. Without 'source_format', its extension also sets the format of 'content' or 'base64_content' (e.g. 'Data.csv').
        content (Optional[str]): Text content for text-based formats (CSV, TSV). Use only for short snippets or content already in memory.
        file_path (Optional[str]): Local file path or file:// URL for any supported format (XLSX, XLS, ODS, CSV, TSV). Appropriate for larger files than content, but file_path may still load the file into memory or perform non-streaming reads. Avoid very large files that could exceed memory or time limits; use streaming/chunked uploads or an alternative API for huge files.
        file_url (Optional[str]): Remote URL to fetch the spreadsheet from (http/https).
        source_format (Optional[str]): Source format hint ('xlsx', 'xls', 'ods', 'csv', 'tsv').
                                       Auto-detected from file_name extension if not provided.
        folder_id (str): The ID of the parent folder. Defaults to 'root'.
        base64_content (Optional[str]): Standard base64-encoded bytes for an XLSX, XLS, or ODS source.
        base64_sha256 (Optional[str]): Expected SHA-256 of decoded base64_content. Recommended for binary payload integrity checks.
        return_upload_url (bool): Return a Google resumable-upload session URL instead of ingesting the source here; the caller PUTs the source bytes there directly (no Authorization header) and Drive converts them. Requires source_format; not combinable with other content sources. Offered only where local file access is disabled.

    Returns:
        str: Confirmation message with the new Google Sheets link, or the resumable upload URL.

    Examples:
        # Import a local Excel file (preferred for batch operations)
        import_to_google_sheets(file_name="Budget", file_path="/path/to/budget.xlsx")

        # Import CSV content directly
        import_to_google_sheets(file_name="Data.csv", content="a,b,c\\n1,2,3", source_format="csv")

        # Import from URL
        import_to_google_sheets(file_name="Remote Sheet", file_url="https://example.com/data.xlsx")

        # Get an upload URL and PUT an XLSX to it directly (hosted servers, large files)
        import_to_google_sheets(file_name="Budget", source_format="xlsx", return_upload_url=True)
    """
    return await _import_with_conversion(
        service,
        tool_name="import_to_google_sheets",
        target_label="Google Sheets spreadsheet",
        id_label="Spreadsheet ID",
        target_mime_type=GOOGLE_SHEETS_MIME_TYPE,
        format_map=GOOGLE_SHEETS_IMPORT_FORMATS,
        user_google_email=user_google_email,
        file_name=file_name,
        content=content,
        file_path=file_path,
        file_url=file_url,
        source_format=source_format,
        folder_id=folder_id,
        base64_content=base64_content,
        base64_sha256=base64_sha256,
        return_upload_url=return_upload_url,
    )


@server.tool(
    title="Get Drive File Permissions",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@handle_http_errors(
    "get_drive_file_permissions", is_read_only=True, service_type="drive"
)
@require_google_service("drive", "drive_read")
async def get_drive_file_permissions(
    service,
    user_google_email: str,
    file_id: str,
) -> str:
    """
    Gets detailed metadata about a Google Drive file including sharing permissions,
    parent folder IDs, ownership, and lifecycle timestamps.

    Args:
        user_google_email (str): The user's Google email address. Required.
        file_id (str): The ID of the file to check permissions for.

    Returns:
        str: Detailed file metadata including parents, owners, timestamps, sharing status, and URLs.
    """
    logger.info(
        f"[get_drive_file_permissions] Checking file {file_id} for {user_google_email}"
    )

    resolved_file_id, _ = await resolve_drive_item(service, file_id)
    file_id = resolved_file_id

    try:
        # Get comprehensive file metadata including permissions with details
        file_metadata = await asyncio.to_thread(
            service.files()
            .get(
                fileId=file_id,
                fields="id, name, mimeType, size, parents, createdTime, modifiedTime, "
                "trashed, driveId, owners(displayName,emailAddress), "
                "permissions(id, type, role, emailAddress, domain, expirationTime, permissionDetails), "
                "webViewLink, webContentLink, shared, sharingUser, viewersCanCopyContent",
                supportsAllDrives=True,
            )
            .execute
        )

        # Format the response
        # Resolve permissions up front: Shared Drive items omit inline permissions
        # (and the `shared` boolean) on files.get(), so fetch via permissions.list().
        _perms_for_shared = file_metadata.get("permissions", [])
        if file_metadata.get("driveId"):
            _perms_for_shared = await asyncio.to_thread(
                list_all_permissions, service, file_id
            )
        parents = file_metadata.get("parents")
        parent_str = ", ".join(parents) if parents else "None (root or orphaned)"
        owners = file_metadata.get("owners") or []
        if owners:
            owner_str = ", ".join(
                (
                    f"{owner.get('displayName') or owner.get('name') or 'Unknown'} "
                    f"({owner.get('emailAddress') or owner.get('email')})"
                )
                if (owner.get("emailAddress") or owner.get("email"))
                else owner.get("displayName") or owner.get("name") or "Unknown"
                for owner in owners
            )
        else:
            owner_str = "None available"

        output_parts = [
            f"File: {file_metadata.get('name', 'Unknown')}",
            f"ID: {file_id}",
            f"Type: {file_metadata.get('mimeType', 'Unknown')}",
            f"Parents: {parent_str}",
            f"Owners: {owner_str}",
            f"Size: {file_metadata.get('size', 'N/A')} bytes",
            f"Created: {file_metadata.get('createdTime', 'N/A')}",
            f"Modified: {file_metadata.get('modifiedTime', 'N/A')}",
            f"Trashed: {file_metadata.get('trashed', False)}",
        ]

        if file_metadata.get("driveId"):
            output_parts.append(f"Shared Drive ID: {file_metadata['driveId']}")

        output_parts.extend(
            [
                "",
                "Sharing Status:",
                f"  Shared: {derive_shared_state(file_metadata, _perms_for_shared)}",
            ]
        )

        # Add sharing user if available
        sharing_user = file_metadata.get("sharingUser")
        if sharing_user:
            output_parts.append(
                f"  Shared by: {sharing_user.get('displayName', 'Unknown')} ({sharing_user.get('emailAddress', 'Unknown')})"
            )

        # Process permissions (already resolved above as _perms_for_shared)
        permissions = _perms_for_shared
        if permissions:
            output_parts.append(f"  Number of permissions: {len(permissions)}")
            output_parts.append("  Permissions:")
            for perm in permissions:
                output_parts.append(f"    - {format_permission_info(perm)}")
        else:
            output_parts.append("  No additional permissions (private file)")

        # Add URLs
        output_parts.extend(
            [
                "",
                "URLs:",
                f"  View Link: {file_metadata.get('webViewLink', 'N/A')}",
            ]
        )

        # webContentLink is only available for files that can be downloaded
        web_content_link = file_metadata.get("webContentLink")
        if web_content_link:
            output_parts.append(f"  Direct Download Link: {web_content_link}")

        has_public_link = check_public_link_permission(permissions)

        if has_public_link:
            output_parts.extend(
                [
                    "",
                    "✅ This file is shared with 'Anyone with the link' - it can be inserted into Google Docs",
                ]
            )
        else:
            output_parts.extend(
                [
                    "",
                    "❌ This file is NOT shared with 'Anyone with the link' - it cannot be inserted into Google Docs",
                    "   To fix: Right-click the file in Google Drive → Share → Anyone with the link → Viewer",
                ]
            )

        return "\n".join(output_parts)

    except Exception as e:
        logger.error(f"Error getting file permissions: {e}")
        return f"Error getting file permissions: {e}"


@server.tool(
    title="Check Drive File Public Access",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@handle_http_errors(
    "check_drive_file_public_access", is_read_only=True, service_type="drive"
)
@require_google_service("drive", "drive_read")
async def check_drive_file_public_access(
    service,
    user_google_email: str,
    file_name: str,
    drive_id: Optional[str] = None,
) -> str:
    """
    Searches for a file by name and checks if it has public link sharing enabled.

    Args:
        user_google_email (str): The user's Google email address. Required.
        file_name (str): The name of the file to check.
        drive_id (Optional[str]): ID of the shared drive to scope the search to. When set, the
                                  underlying files.list call uses corpora='drive' and the given
                                  driveId, which is required to reliably find files that live only
                                  in that shared drive. When None, behaviour is unchanged
                                  (default API corpora applies).

    Returns:
        str: Information about the file's sharing status and whether it can be used in Google Docs.
    """
    logger.info(
        f"[check_drive_file_public_access] Invoked. "
        f"file_name_len={len(file_name) if file_name else 0}"
        + (f" within drive_id={drive_id}" if drive_id else "")
    )
    logger.debug(f"[check_drive_file_public_access] Searching for {file_name}")

    # Search for the file
    escaped_name = escape_drive_query_value(file_name)
    query = f"name = '{escaped_name}'"

    list_params: Dict[str, Any] = {
        "q": query,
        "pageSize": 10,
        "fields": "files(id, name, mimeType, webViewLink)",
        "supportsAllDrives": True,
        "includeItemsFromAllDrives": True,
    }
    if drive_id:
        list_params["corpora"] = "drive"
        list_params["driveId"] = drive_id

    results = await asyncio.to_thread(service.files().list(**list_params).execute)

    files = results.get("files", [])
    if not files:
        return f"No file found with name '{file_name}'"

    if len(files) > 1:
        output_parts = [f"Found {len(files)} files with name '{file_name}':"]
        for f in files:
            output_parts.append(f"  - {f['name']} (ID: {f['id']})")
        output_parts.append("\nChecking the first file...")
        output_parts.append("")
    else:
        output_parts = []

    # Check permissions for the first file
    file_id = files[0]["id"]
    resolved_file_id, _ = await resolve_drive_item(service, file_id)
    file_id = resolved_file_id

    # Get detailed permissions
    file_metadata = await asyncio.to_thread(
        service.files()
        .get(
            fileId=file_id,
            fields="id, name, mimeType, driveId, permissions, webViewLink, webContentLink, shared",
            supportsAllDrives=True,
        )
        .execute
    )

    permissions = file_metadata.get("permissions", [])
    # Shared Drive items do not return inline permissions on files.get(); fall
    # back to permissions.list() so 'anyone with link' surfaces correctly.
    if file_metadata.get("driveId"):
        permissions = await asyncio.to_thread(list_all_permissions, service, file_id)

    has_public_link = check_public_link_permission(permissions)

    output_parts.extend(
        [
            f"File: {file_metadata['name']}",
            f"ID: {file_id}",
            f"Type: {file_metadata['mimeType']}",
            f"Shared: {derive_shared_state(file_metadata, permissions)}",
            "",
        ]
    )

    if has_public_link:
        output_parts.extend(
            [
                "✅ PUBLIC ACCESS ENABLED - This file can be inserted into Google Docs",
                f"Use with insert_doc_image_url: {get_drive_image_url(file_id)}",
            ]
        )
    else:
        output_parts.extend(
            [
                "❌ NO PUBLIC ACCESS - Cannot insert into Google Docs",
                "Fix: Drive → Share → 'Anyone with the link' → 'Viewer'",
            ]
        )

    return "\n".join(output_parts)


@server.tool(
    title="Update Drive File",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@hide_local_file_args("file_path")
@hide_remote_only_args("return_upload_url")
@handle_http_errors("update_drive_file", is_read_only=False, service_type="drive")
@require_google_service("drive", "drive_file")
async def update_drive_file(
    service,
    user_google_email: str,
    file_id: str,
    # File metadata updates
    name: Optional[str] = None,
    description: Optional[str] = None,
    mime_type: Optional[str] = None,
    # Folder organization
    add_parents: Optional[str] = None,  # Comma-separated folder IDs to add
    remove_parents: Optional[str] = None,  # Comma-separated folder IDs to remove
    # File status
    starred: Optional[bool] = None,
    trashed: Optional[bool] = None,
    # Sharing and permissions
    writers_can_share: Optional[bool] = None,
    copy_requires_writer_permission: Optional[bool] = None,
    # Custom properties
    properties: Optional[dict] = None,  # User-visible custom properties
    # Content replacement (re-import with format conversion, preserving the file ID)
    content: Optional[str] = None,  # Text content (markdown, TXT, HTML)
    file_path: Optional[str] = None,  # Local file path (DOCX, ODT, etc.)
    file_url: Optional[str] = None,  # Remote URL to fetch content from
    source_format: Optional[str] = None,  # Format hint (md, docx, txt, html, rtf, odt)
    mode: str = "replace",  # replace | append | prepend
    return_upload_url: bool = False,
) -> str:
    """
    Updates metadata, properties, and/or content of a Google Drive file.

    Providing new content (inline as ``content``, fetched from ``file_url``, or on a
    local server read from a file path) replaces the file's content in place,
    preserving the existing file ID, sharing, comments, and links.
    For native Google Docs/Sheets/Slides the source is uploaded with its source MIME
    type so the Drive API applies the same format conversion as import_to_google_doc
    (markdown headings, tables, bold, etc.). For any other file (.md, .txt, .pdf, ...)
    there is nothing to convert, so the bytes are written back as-is under the file's
    own MIME type. Metadata and content can be updated in a single call.

    ``mode='append'``/``'prepend'`` splice ``content`` onto the file's existing text
    server-side, so only the new text has to be supplied — no need to send the whole
    file back to rewrite it.

    Drive shortcuts are handled according to the kind of update: supported
    resource-local metadata changes (rename, move, trash, star, description, and
    custom properties) apply to the supplied shortcut, while content replacement
    follows the shortcut and updates its target. To avoid applying metadata to the
    wrong resource, a shortcut call cannot combine content with resource-local
    metadata. Update the shortcut metadata and target content in separate calls.

    Args:
        user_google_email (str): The user's Google email address. Required.
        file_id (str): The ID of the file to update. Required.
        name (Optional[str]): New name for the file.
        description (Optional[str]): New description for the file.
        mime_type (Optional[str]): New MIME type (note: changing type may require
            content upload). For a shortcut ID, this must accompany content and applies
            to the resolved target.
        add_parents (Optional[str]): Comma-separated folder IDs to add as parents.
        remove_parents (Optional[str]): Comma-separated folder IDs to remove from parents.
        starred (Optional[bool]): Whether to star/unstar the file.
        trashed (Optional[bool]): Whether to move file to/from trash.
        writers_can_share (Optional[bool]): Whether editors can share the file. Pass the
            target ID directly; this cannot be changed on a shortcut resource.
        copy_requires_writer_permission (Optional[bool]): Whether copying requires writer
            permission. Pass the target ID directly; this cannot be changed on a
            shortcut resource.
        properties (Optional[dict]): Custom key-value properties for the file.
        content (Optional[str]): New text content for text-based formats (markdown, TXT, HTML).
        file_path (Optional[str]): Local file path for binary formats (DOCX, ODT). Supports file:// URLs.
        file_url (Optional[str]): Remote http(s) URL to fetch new content from.
        source_format (Optional[str]): Source format hint for conversion
            (md, markdown, docx, txt, html, rtf, odt). Auto-detected when omitted, and
            ignored for non-Google files, which are uploaded without conversion.
            Provide at most one content source.
        mode (str): How to apply the new content — 'replace' (default), 'append', or
            'prepend'. Append/prepend require 'content' and a UTF-8 text file such as
            .md or .txt; a newline is inserted at the seam if neither side has one.
            For native Google Docs use insert_doc_elements, modify_doc_text, or
            find_and_replace_doc, which edit in place instead of rewriting the file.
        return_upload_url (bool): Return a Google resumable-upload session URL to
            PUT the replacement bytes to directly (no Authorization header); any
            metadata changes take effect with the upload. Only with
            mode='replace'; not combinable with another content source. Here
            mime_type names the MIME type of the bytes to be uploaded; on a native
            Google file it is required, names only that, and leaves the file's type
            untouched. Offered only where local file access is disabled.

    Returns:
        str: Confirmation message with details of the updates applied, or the
            resumable upload URL.
    """
    logger.info(f"[update_drive_file] Updating file {file_id} for {user_google_email}")

    if mode not in CONTENT_UPDATE_MODES:
        raise ValueError(
            f"Unsupported mode: '{mode}'. Supported: {', '.join(CONTENT_UPDATE_MODES)}."
        )
    if return_upload_url:
        if local_file_access_enabled():
            raise upload_url_not_offered_error(("file_path", "content"))
        if mode != "replace":
            raise ValueError(
                "return_upload_url replaces the file's whole content; it cannot be "
                f"combined with mode='{mode}'."
            )
        reject_sources_with_upload_url(
            "replaces the content",
            content=content,
            file_path=file_path,
            file_url=file_url,
            source_format=source_format,
        )
        if mime_type is not None:
            mime_type = mime_type.strip().lower() or None
    if mode != "replace" and mime_type is not None:
        raise ValueError(f"mime_type cannot be set when mode='{mode}'.")
    if mode != "replace" and content is None:
        raise ValueError(
            f"mode='{mode}' requires 'content' (the text to add); other content "
            "sources are only supported with mode='replace'."
        )

    replacing_content = return_upload_url or any(
        x is not None for x in (content, file_path, file_url)
    )
    current_file_fields = (
        "name, description, mimeType, parents, starred, trashed, webViewLink, "
        "writersCanShare, copyRequiresWriterPermission, properties"
    )
    supplied_file_id = file_id
    resolved_file_id, current_file = await resolve_drive_item(
        service,
        supplied_file_id,
        extra_fields=current_file_fields,
        # Inspect the supplied resource before deciding whether a content update may
        # safely follow a shortcut. This prevents metadata in a mixed call from being
        # silently applied to the shortcut target.
        follow_shortcuts=False,
    )
    supplied_file_is_shortcut = current_file.get("mimeType") == SHORTCUT_MIME_TYPE

    if supplied_file_is_shortcut:
        resource_local_updates = [
            field
            for field, requested in (
                ("name", name is not None),
                ("description", description is not None),
                ("add_parents", bool(add_parents)),
                ("remove_parents", bool(remove_parents)),
                ("starred", starred is not None),
                ("trashed", trashed is not None),
                ("writers_can_share", writers_can_share is not None),
                (
                    "copy_requires_writer_permission",
                    copy_requires_writer_permission is not None,
                ),
                ("properties", properties is not None),
            )
            if requested
        ]
        if replacing_content and resource_local_updates:
            raise ValueError(
                "Content and shortcut-local metadata cannot be updated in one call "
                f"({', '.join(resource_local_updates)}). Update the shortcut metadata "
                "and target content in separate calls."
            )

        unsupported_shortcut_updates = [
            field
            for field, requested in (
                ("mime_type", mime_type is not None and not replacing_content),
                ("writers_can_share", writers_can_share is not None),
                (
                    "copy_requires_writer_permission",
                    copy_requires_writer_permission is not None,
                ),
            )
            if requested
        ]
        if unsupported_shortcut_updates:
            raise ValueError(
                "These fields cannot be updated on a Drive shortcut: "
                f"{', '.join(unsupported_shortcut_updates)}. Pass the target file ID "
                "to change target MIME or permission controls."
            )

        if replacing_content:
            resolved_file_id, current_file = await resolve_drive_item(
                service,
                supplied_file_id,
                extra_fields=current_file_fields,
                follow_shortcuts=True,
            )
    file_id = resolved_file_id

    # Build the update body with only specified fields
    update_body = {}
    if name is not None:
        update_body["name"] = name
    if description is not None:
        update_body["description"] = description
    if mime_type is not None:
        update_body["mimeType"] = mime_type
    if starred is not None:
        update_body["starred"] = starred
    if trashed is not None:
        update_body["trashed"] = trashed
    if writers_can_share is not None:
        update_body["writersCanShare"] = writers_can_share
    if copy_requires_writer_permission is not None:
        update_body["copyRequiresWriterPermission"] = copy_requires_writer_permission
    if properties is not None:
        update_body["properties"] = properties

    async def _resolve_parent_arguments(parent_arg: Optional[str]) -> Optional[str]:
        if not parent_arg:
            return None
        parent_ids = [part.strip() for part in parent_arg.split(",") if part.strip()]
        if not parent_ids:
            return None

        resolved_ids = []
        for parent in parent_ids:
            resolved_parent = await resolve_folder_id(service, parent)
            resolved_ids.append(resolved_parent)
        return ",".join(resolved_ids)

    resolved_add_parents = await _resolve_parent_arguments(add_parents)
    resolved_remove_parents = await _resolve_parent_arguments(remove_parents)

    # Build query parameters for parent changes
    query_params = {
        "fileId": file_id,
        "supportsAllDrives": True,
        "fields": "id, name, description, mimeType, parents, starred, trashed, webViewLink, writersCanShare, copyRequiresWriterPermission, properties",
    }

    if resolved_add_parents:
        query_params["addParents"] = resolved_add_parents
    if resolved_remove_parents:
        query_params["removeParents"] = resolved_remove_parents

    # Only include body if there are updates
    if update_body:
        query_params["body"] = update_body

    if return_upload_url:
        current_mime = current_file.get("mimeType") or ""
        format_map = native_replace_format_map(current_mime)
        if format_map is not None:
            # mime_type names the uploaded bytes here; Drive rejects a metadata
            # mimeType change on a native file.
            update_body.pop("mimeType", None)
        upload_mime = mime_type or current_mime or "application/octet-stream"
        if upload_mime.startswith(GOOGLE_APPS_MIME_PREFIX):
            raise ValueError(
                f"This file is a native Google type ({upload_mime}); pass mime_type "
                "with the MIME type of the bytes you will upload (e.g. 'text/markdown') "
                "so Drive knows what it is converting from."
            )
        if format_map is not None and upload_mime not in format_map.values():
            raise ValueError(
                f"Unsupported mime_type for a {current_mime} upload: '{upload_mime}'. "
                f"Supported: {', '.join(dict.fromkeys(format_map.values()))}."
            )
        upload_url = await initiate_resumable_upload_session(
            service,
            upload_mime_type=upload_mime,
            file_metadata=update_body,
            file_id=file_id,
            query={
                k: query_params[k]
                for k in ("addParents", "removeParents")
                if k in query_params
            },
        )
        logger.info(f"[update_drive_file] Returned resumable upload URL for {file_id}.")
        return resumable_upload_result(
            "Resumable upload session created to replace the content of "
            f"'{current_file.get('name', file_id)}' (ID {file_id}, for {user_google_email}).",
            upload_url,
            upload_mime,
        )

    # Native Google files take replacement content through Drive's import conversion
    # (the engine import_to_google_doc uses); any other file has nothing to convert,
    # so its bytes stream back verbatim under the same file ID.
    remote_file_data = None
    format_map = None
    content_update_lock = (
        _get_content_update_lock(file_id) if replacing_content else None
    )
    if content_update_lock is not None:
        await content_update_lock.acquire()
    try:
        if replacing_content:
            target_mime_type = mime_type or current_file.get("mimeType") or ""
            format_map = native_replace_format_map(target_mime_type)

            if mode != "replace":
                if format_map is not None:
                    raise ValueError(
                        f"mode='{mode}' is only supported for non-Google files, because a "
                        f"native {target_mime_type} would have to be exported and re-imported "
                        "to splice text in. Use insert_doc_elements, modify_doc_text, or "
                        "find_and_replace_doc to edit a Google Doc in place."
                    )
                existing_bytes = await _download_file_bytes(service, file_id)
                try:
                    existing_text = existing_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ValueError(
                        f"mode='{mode}' requires a UTF-8 text file, but "
                        f"'{current_file.get('name', file_id)}' ({target_mime_type}) "
                        "could not be decoded as text."
                    ) from exc
                content = _splice_content(existing_text, content, mode)

            media, _source_mime_type, remote_file_data = await _resolve_import_media(
                tool_name="update_drive_file",
                file_name=name or current_file.get("name", ""),
                content=content,
                file_path=file_path,
                file_url=file_url,
                source_format=source_format,
                format_map=format_map,
                passthrough_mime_type=(
                    None
                    if format_map
                    else (target_mime_type or "application/octet-stream")
                ),
                upload_type_param="mime_type",
            )
            query_params["media_body"] = media

        # Perform the update while append/prepend still hold the file lock.
        updated_file = await asyncio.to_thread(
            service.files().update(**query_params).execute,
            num_retries=GOOGLE_API_WRITE_RETRIES if replacing_content else 0,
        )
    finally:
        if remote_file_data is not None:
            remote_file_data.close()
        if content_update_lock is not None:
            content_update_lock.release()

    # Build response message
    output_parts = [
        f"✅ Successfully updated file: {updated_file.get('name', current_file['name'])}"
    ]
    output_parts.append(f"   File ID: {file_id}")

    # Report what changed
    changes = []
    if name is not None and name != current_file.get("name"):
        changes.append(f"   • Name: '{current_file.get('name')}' → '{name}'")
    if description is not None:
        old_desc_value = current_file.get("description")
        new_desc_value = description
        should_report_change = (old_desc_value or "") != (new_desc_value or "")
        if should_report_change:
            old_desc_display = (
                old_desc_value if old_desc_value not in (None, "") else "(empty)"
            )
            new_desc_display = (
                new_desc_value if new_desc_value not in (None, "") else "(empty)"
            )
            changes.append(f"   • Description: {old_desc_display} → {new_desc_display}")
    if add_parents:
        changes.append(f"   • Added to folder(s): {add_parents}")
    if remove_parents:
        changes.append(f"   • Removed from folder(s): {remove_parents}")
    current_starred = current_file.get("starred")
    if starred is not None and starred != current_starred:
        star_status = "starred" if starred else "unstarred"
        changes.append(f"   • File {star_status}")
    current_trashed = current_file.get("trashed")
    if trashed is not None and trashed != current_trashed:
        trash_status = "moved to trash" if trashed else "restored from trash"
        changes.append(f"   • File {trash_status}")
    current_writers_can_share = current_file.get("writersCanShare")
    if writers_can_share is not None and writers_can_share != current_writers_can_share:
        share_status = "can" if writers_can_share else "cannot"
        changes.append(f"   • Writers {share_status} share the file")
    current_copy_requires_writer_permission = current_file.get(
        "copyRequiresWriterPermission"
    )
    if (
        copy_requires_writer_permission is not None
        and copy_requires_writer_permission != current_copy_requires_writer_permission
    ):
        copy_status = (
            "requires" if copy_requires_writer_permission else "doesn't require"
        )
        changes.append(f"   • Copying {copy_status} writer permission")
    if properties:
        changes.append(f"   • Updated custom properties: {properties}")
    if replacing_content:
        result_mime_type = updated_file.get(
            "mimeType", current_file.get("mimeType", "file type")
        )
        written_as = "converted to" if format_map else "written as"
        if mode == "replace":
            source = "content" if content is not None else (file_path or file_url)
            detail = f"Replaced content from {source}"
        else:
            detail = f"{'Appended' if mode == 'append' else 'Prepended'} text"
        changes.append(f"   • {detail} ({written_as} {result_mime_type})")

    if changes:
        output_parts.append("")
        output_parts.append("Changes applied:")
        output_parts.extend(changes)
    else:
        output_parts.append("   (No changes were made)")

    output_parts.append("")
    output_parts.append(f"View file: {updated_file.get('webViewLink', '#')}")

    return "\n".join(output_parts)


@server.tool(
    title="Get Drive Shareable Link",
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
@handle_http_errors("get_drive_shareable_link", is_read_only=True, service_type="drive")
@require_google_service("drive", "drive_read")
async def get_drive_shareable_link(
    service,
    user_google_email: str,
    file_id: str,
) -> str:
    """
    Gets the shareable link for a Google Drive file or folder.

    Args:
        user_google_email (str): The user's Google email address. Required.
        file_id (str): The ID of the file or folder to get the shareable link for. Required.

    Returns:
        str: The shareable links and current sharing status.
    """
    logger.info(
        f"[get_drive_shareable_link] Invoked. Email: '{user_google_email}', File ID: '{file_id}'"
    )

    resolved_file_id, _ = await resolve_drive_item(service, file_id)
    file_id = resolved_file_id

    file_metadata = await asyncio.to_thread(
        service.files()
        .get(
            fileId=file_id,
            fields="id, name, mimeType, webViewLink, webContentLink, shared, "
            "permissions(id, type, role, emailAddress, domain, expirationTime)",
            supportsAllDrives=True,
        )
        .execute
    )

    output_parts = [
        f"File: {file_metadata.get('name', 'Unknown')}",
        f"ID: {file_id}",
        f"Type: {file_metadata.get('mimeType', 'Unknown')}",
        f"Shared: {file_metadata.get('shared', False)}",
        "",
        "Links:",
        f"  View: {file_metadata.get('webViewLink', 'N/A')}",
    ]

    web_content_link = file_metadata.get("webContentLink")
    if web_content_link:
        output_parts.append(f"  Download: {web_content_link}")

    permissions = file_metadata.get("permissions", [])
    if permissions:
        output_parts.append("")
        output_parts.append("Current permissions:")
        for perm in permissions:
            output_parts.append(f"  - {format_permission_info(perm)}")

    return "\n".join(output_parts)


@server.tool(
    title="Manage Drive Access",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@handle_http_errors("manage_drive_access", is_read_only=False, service_type="drive")
@require_google_service("drive", "drive_file")
async def manage_drive_access(
    service,
    user_google_email: str,
    file_id: str,
    action: str,
    share_with: Optional[str] = None,
    role: Optional[str] = None,
    share_type: str = "user",
    permission_id: Optional[str] = None,
    recipients: Optional[List[Dict[str, Any]]] = None,
    send_notification: bool = True,
    email_message: Optional[str] = None,
    expiration_time: Optional[str] = None,
    allow_file_discovery: Optional[bool] = None,
    new_owner_email: Optional[str] = None,
    move_to_new_owners_root: bool = False,
) -> str:
    """
    Consolidated tool for managing Google Drive file and folder access permissions.

    Supports granting, batch-granting, updating, revoking permissions, and
    transferring file ownership -- all through a single entry point.

    Args:
        user_google_email (str): The user's Google email address. Required.
        file_id (str): The ID of the file or folder. Required.
        action (str): The access management action to perform. Required. One of:
            - "grant": Share with a single user, group, domain, or anyone.
            - "grant_batch": Share with multiple recipients in one call.
            - "update": Modify an existing permission (role or expiration).
            - "revoke": Remove an existing permission.
            - "transfer_owner": Transfer file ownership to another user.
        share_with (Optional[str]): Email address (user/group), domain name (domain),
            or omit for 'anyone'. Used by "grant".
        role (Optional[str]): Permission role -- 'reader', 'commenter', or 'writer'.
            Used by "grant" (defaults to 'reader') and "update".
        share_type (str): Type of sharing -- 'user', 'group', 'domain', or 'anyone'.
            Used by "grant". Defaults to 'user'.
        permission_id (Optional[str]): The permission ID to modify or remove.
            Required for "update" and "revoke" actions.
        recipients (Optional[List[Dict[str, Any]]]): List of recipient objects for
            "grant_batch". Each should have: email (str), role (str, optional),
            share_type (str, optional), expiration_time (str, optional). For domain
            shares use 'domain' field instead of 'email'.
        send_notification (bool): Whether to send notification emails. Defaults to True.
            Used by "grant" and "grant_batch".
        email_message (Optional[str]): Custom notification email message.
            Used by "grant" and "grant_batch".
        expiration_time (Optional[str]): Expiration in RFC 3339 format
            (e.g., "2025-01-15T00:00:00Z"). Used by "grant" and "update".
        allow_file_discovery (Optional[bool]): For 'domain'/'anyone' shares, whether
            the file appears in search. Used by "grant".
        new_owner_email (Optional[str]): Email of the new owner.
            Required for "transfer_owner".
        move_to_new_owners_root (bool): Move file to the new owner's My Drive root.
            Defaults to False. Used by "transfer_owner".

    Returns:
        str: Confirmation with details of the permission change applied.
    """
    valid_actions = ("grant", "grant_batch", "update", "revoke", "transfer_owner")
    if action not in valid_actions:
        raise ValueError(
            f"Invalid action '{action}'. Must be one of: {', '.join(valid_actions)}"
        )

    logger.info(
        f"[manage_drive_access] Invoked. Email: '{user_google_email}', "
        f"File ID: '{file_id}', Action: '{action}'"
    )

    # --- grant: share with a single recipient ---
    if action == "grant":
        effective_role = role or "reader"
        validate_share_role(effective_role)
        validate_share_type(share_type)

        if share_type in ("user", "group") and not share_with:
            raise ValueError(f"share_with is required for share_type '{share_type}'")
        if share_type == "domain" and not share_with:
            raise ValueError(
                "share_with (domain name) is required for share_type 'domain'"
            )

        resolved_file_id, file_metadata = await resolve_drive_item(
            service, file_id, extra_fields="name, webViewLink"
        )
        file_id = resolved_file_id

        permission_body: Dict[str, Any] = {
            "type": share_type,
            "role": effective_role,
        }
        if share_type in ("user", "group"):
            permission_body["emailAddress"] = share_with
        elif share_type == "domain":
            permission_body["domain"] = share_with

        if expiration_time:
            validate_expiration_time(expiration_time)
            permission_body["expirationTime"] = expiration_time

        if share_type in ("domain", "anyone") and allow_file_discovery is not None:
            permission_body["allowFileDiscovery"] = allow_file_discovery

        create_params: Dict[str, Any] = {
            "fileId": file_id,
            "body": permission_body,
            "supportsAllDrives": True,
            "fields": "id, type, role, emailAddress, domain, expirationTime",
        }
        if share_type in ("user", "group"):
            create_params["sendNotificationEmail"] = send_notification
            if email_message:
                create_params["emailMessage"] = email_message

        created_permission = await asyncio.to_thread(
            service.permissions().create(**create_params).execute
        )

        return "\n".join(
            [
                f"Successfully shared '{file_metadata.get('name', 'Unknown')}'",
                "",
                "Permission created:",
                f"  - {format_permission_info(created_permission)}",
                "",
                f"View link: {file_metadata.get('webViewLink', 'N/A')}",
            ]
        )

    # --- grant_batch: share with multiple recipients ---
    if action == "grant_batch":
        if not recipients:
            raise ValueError("recipients list is required for 'grant_batch' action")

        resolved_file_id, file_metadata = await resolve_drive_item(
            service, file_id, extra_fields="name, webViewLink"
        )
        file_id = resolved_file_id

        results: List[str] = []
        success_count = 0
        failure_count = 0

        for recipient in recipients:
            r_share_type = recipient.get("share_type", "user")

            if r_share_type == "domain":
                domain = recipient.get("domain")
                if not domain:
                    results.append("  - Skipped: missing domain for domain share")
                    failure_count += 1
                    continue
                identifier = domain
            else:
                r_email = recipient.get("email")
                if not r_email:
                    results.append("  - Skipped: missing email address")
                    failure_count += 1
                    continue
                identifier = r_email

            r_role = recipient.get("role", "reader")
            try:
                validate_share_role(r_role)
            except ValueError as e:
                results.append(f"  - {identifier}: Failed - {e}")
                failure_count += 1
                continue

            try:
                validate_share_type(r_share_type)
            except ValueError as e:
                results.append(f"  - {identifier}: Failed - {e}")
                failure_count += 1
                continue

            r_perm_body: Dict[str, Any] = {
                "type": r_share_type,
                "role": r_role,
            }
            if r_share_type == "domain":
                r_perm_body["domain"] = identifier
            else:
                r_perm_body["emailAddress"] = identifier

            if recipient.get("expiration_time"):
                try:
                    validate_expiration_time(recipient["expiration_time"])
                    r_perm_body["expirationTime"] = recipient["expiration_time"]
                except ValueError as e:
                    results.append(f"  - {identifier}: Failed - {e}")
                    failure_count += 1
                    continue

            r_create_params: Dict[str, Any] = {
                "fileId": file_id,
                "body": r_perm_body,
                "supportsAllDrives": True,
                "fields": "id, type, role, emailAddress, domain, expirationTime",
            }
            if r_share_type in ("user", "group"):
                r_create_params["sendNotificationEmail"] = send_notification
                if email_message:
                    r_create_params["emailMessage"] = email_message

            try:
                created_perm = await asyncio.to_thread(
                    service.permissions().create(**r_create_params).execute
                )
                results.append(f"  - {format_permission_info(created_perm)}")
                success_count += 1
            except HttpError as e:
                results.append(f"  - {identifier}: Failed - {str(e)}")
                failure_count += 1

        output_parts = [
            f"Batch share results for '{file_metadata.get('name', 'Unknown')}'",
            "",
            f"Summary: {success_count} succeeded, {failure_count} failed",
            "",
            "Results:",
        ]
        output_parts.extend(results)
        output_parts.extend(
            [
                "",
                f"View link: {file_metadata.get('webViewLink', 'N/A')}",
            ]
        )
        return "\n".join(output_parts)

    # --- update: modify an existing permission ---
    if action == "update":
        if not permission_id:
            raise ValueError("permission_id is required for 'update' action")
        if not role and not expiration_time:
            raise ValueError(
                "Must provide at least one of: role, expiration_time for 'update' action"
            )

        if role:
            validate_share_role(role)
        if expiration_time:
            validate_expiration_time(expiration_time)

        resolved_file_id, file_metadata = await resolve_drive_item(
            service, file_id, extra_fields="name"
        )
        file_id = resolved_file_id

        effective_role = role
        if not effective_role:
            current_permission = await asyncio.to_thread(
                service.permissions()
                .get(
                    fileId=file_id,
                    permissionId=permission_id,
                    supportsAllDrives=True,
                    fields="role",
                )
                .execute
            )
            effective_role = current_permission.get("role")

        update_body: Dict[str, Any] = {"role": effective_role}
        if expiration_time:
            update_body["expirationTime"] = expiration_time

        updated_permission = await asyncio.to_thread(
            service.permissions()
            .update(
                fileId=file_id,
                permissionId=permission_id,
                body=update_body,
                supportsAllDrives=True,
                fields="id, type, role, emailAddress, domain, expirationTime",
            )
            .execute
        )

        return "\n".join(
            [
                f"Successfully updated permission on '{file_metadata.get('name', 'Unknown')}'",
                "",
                "Updated permission:",
                f"  - {format_permission_info(updated_permission)}",
            ]
        )

    # --- revoke: remove an existing permission ---
    if action == "revoke":
        if not permission_id:
            raise ValueError("permission_id is required for 'revoke' action")

        resolved_file_id, file_metadata = await resolve_drive_item(
            service, file_id, extra_fields="name"
        )
        file_id = resolved_file_id

        await asyncio.to_thread(
            service.permissions()
            .delete(
                fileId=file_id,
                permissionId=permission_id,
                supportsAllDrives=True,
            )
            .execute
        )

        return "\n".join(
            [
                f"Successfully removed permission from '{file_metadata.get('name', 'Unknown')}'",
                "",
                f"Permission ID '{permission_id}' has been revoked.",
            ]
        )

    # --- transfer_owner: transfer file ownership ---
    # action == "transfer_owner"
    if not new_owner_email:
        raise ValueError("new_owner_email is required for 'transfer_owner' action")

    resolved_file_id, file_metadata = await resolve_drive_item(
        service, file_id, extra_fields="name, owners"
    )
    file_id = resolved_file_id

    current_owners = file_metadata.get("owners", [])
    current_owner_emails = [o.get("emailAddress", "") for o in current_owners]

    transfer_body: Dict[str, Any] = {
        "type": "user",
        "role": "owner",
        "emailAddress": new_owner_email,
    }

    await asyncio.to_thread(
        service.permissions()
        .create(
            fileId=file_id,
            body=transfer_body,
            transferOwnership=True,
            moveToNewOwnersRoot=move_to_new_owners_root,
            supportsAllDrives=True,
            fields="id, type, role, emailAddress",
        )
        .execute
    )

    output_parts = [
        f"Successfully transferred ownership of '{file_metadata.get('name', 'Unknown')}'",
        "",
        f"New owner: {new_owner_email}",
        f"Previous owner(s): {', '.join(current_owner_emails) or 'Unknown'}",
    ]
    if move_to_new_owners_root:
        output_parts.append(f"File moved to {new_owner_email}'s My Drive root.")
    output_parts.extend(["", "Note: Previous owner now has editor access."])

    return "\n".join(output_parts)


@server.tool(
    title="Copy Drive File",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@handle_http_errors("copy_drive_file", is_read_only=False, service_type="drive")
@require_google_service("drive", "drive_file")
async def copy_drive_file(
    service,
    user_google_email: str,
    file_id: str,
    new_name: Optional[str] = None,
    parent_folder_id: str = "root",
    copy_comments: bool = False,
) -> str:
    """
    Creates a copy of an existing Google Drive file.

    This tool copies the template document to a new location with an optional new name.
    The copy maintains all formatting and content from the original file.

    Args:
        user_google_email (str): The user's Google email address. Required.
        file_id (str): The ID of the file to copy. Required.
        new_name (Optional[str]): New name for the copied file. If not provided, uses "Copy of [original name]".
        parent_folder_id (str): The ID of the folder where the copy should be created. Defaults to 'root' (My Drive).
        copy_comments (bool): Copy open comments and suggestions (Docs/Sheets/Slides only). Defaults to False.

    Returns:
        str: Confirmation message with details of the copied file and its link.
    """
    logger.info(
        f"[copy_drive_file] Invoked. Email: '{user_google_email}', File ID: '{file_id}', New name: '{new_name}', Parent folder: '{parent_folder_id}'"
    )

    resolved_file_id, file_metadata = await resolve_drive_item(
        service, file_id, extra_fields="name, webViewLink, mimeType"
    )
    file_id = resolved_file_id
    original_name = file_metadata.get("name", "Unknown File")

    resolved_folder_id = await resolve_folder_id(service, parent_folder_id)

    copy_body = {}
    if new_name:
        copy_body["name"] = new_name
    else:
        copy_body["name"] = f"Copy of {original_name}"

    copy_body["parents"] = [resolved_folder_id]

    copied_file = await asyncio.to_thread(
        service.files()
        .copy(
            fileId=file_id,
            body=copy_body,
            supportsAllDrives=True,
            copyComments=copy_comments,
            fields="id, name, webViewLink, mimeType, parents",
        )
        .execute
    )

    output_parts = [
        f"Successfully copied '{original_name}'",
        "",
        f"Original file ID: {file_id}",
        f"New file ID: {copied_file.get('id', 'N/A')}",
        f"New file name: {copied_file.get('name', 'Unknown')}",
        f"File type: {copied_file.get('mimeType', 'Unknown')}",
        f"Location: {parent_folder_id}",
        "",
        f"View copied file: {copied_file.get('webViewLink', 'N/A')}",
    ]

    return "\n".join(output_parts)


@server.tool(
    title="Set Drive File Permissions",
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ),
)
@handle_http_errors(
    "set_drive_file_permissions", is_read_only=False, service_type="drive"
)
@require_google_service("drive", "drive_file")
async def set_drive_file_permissions(
    service,
    user_google_email: str,
    file_id: str,
    link_sharing: Optional[str] = None,
    writers_can_share: Optional[bool] = None,
    copy_requires_writer_permission: Optional[bool] = None,
) -> str:
    """
    Sets file-level sharing settings and controls link sharing for a Google Drive file or folder.

    This is a high-level tool for the most common permission changes. Use this to toggle
    "anyone with the link" access or configure file-level sharing behavior. For managing
    individual user/group permissions, use share_drive_file or update_drive_permission instead.

    Args:
        user_google_email (str): The user's Google email address. Required.
        file_id (str): The ID of the file or folder. Required.
        link_sharing (Optional[str]): Control "anyone with the link" access for the file.
            - "off": Disable "anyone with the link" access for this file.
            - "reader": Anyone with the link can view.
            - "commenter": Anyone with the link can comment.
            - "writer": Anyone with the link can edit.
        writers_can_share (Optional[bool]): Whether editors can change permissions and share.
            If False, only the owner can share. Defaults to None (no change).
        copy_requires_writer_permission (Optional[bool]): Whether viewers and commenters
            are prevented from copying, printing, or downloading. Defaults to None (no change).

    Returns:
        str: Summary of all permission changes applied to the file.
    """
    logger.info(
        f"[set_drive_file_permissions] Invoked. Email: '{user_google_email}', "
        f"File ID: '{file_id}', Link sharing: '{link_sharing}', "
        f"Writers can share: {writers_can_share}, Copy restriction: {copy_requires_writer_permission}"
    )

    if (
        link_sharing is None
        and writers_can_share is None
        and copy_requires_writer_permission is None
    ):
        raise ValueError(
            "Must provide at least one of: link_sharing, writers_can_share, copy_requires_writer_permission"
        )

    valid_link_sharing = {"off", "reader", "commenter", "writer"}
    if link_sharing is not None and link_sharing not in valid_link_sharing:
        raise ValueError(
            f"Invalid link_sharing '{link_sharing}'. Must be one of: {', '.join(sorted(valid_link_sharing))}"
        )

    resolved_file_id, file_metadata = await resolve_drive_item(
        service, file_id, extra_fields="name, webViewLink"
    )
    file_id = resolved_file_id
    file_name = file_metadata.get("name", "Unknown")

    output_parts = [f"Permission settings updated for '{file_name}'", ""]
    changes_made = []

    # Handle file-level settings via files().update()
    file_update_body = {}
    if writers_can_share is not None:
        file_update_body["writersCanShare"] = writers_can_share
    if copy_requires_writer_permission is not None:
        file_update_body["copyRequiresWriterPermission"] = (
            copy_requires_writer_permission
        )

    if file_update_body:
        await asyncio.to_thread(
            service.files()
            .update(
                fileId=file_id,
                body=file_update_body,
                supportsAllDrives=True,
                fields="id",
            )
            .execute
        )
        if writers_can_share is not None:
            state = "allowed" if writers_can_share else "restricted to owner"
            changes_made.append(f"  - Editors sharing: {state}")
        if copy_requires_writer_permission is not None:
            state = "restricted" if copy_requires_writer_permission else "allowed"
            changes_made.append(f"  - Viewers copy/print/download: {state}")

    # Handle link sharing via permissions API
    if link_sharing is not None:
        current_permissions = await asyncio.to_thread(
            list_all_permissions, service, file_id
        )
        anyone_perms = [p for p in current_permissions if p.get("type") == "anyone"]

        if link_sharing == "off":
            if anyone_perms:
                for perm in anyone_perms:
                    await asyncio.to_thread(
                        service.permissions()
                        .delete(
                            fileId=file_id,
                            permissionId=perm["id"],
                            supportsAllDrives=True,
                        )
                        .execute
                    )
                changes_made.append(
                    "  - Link sharing: disabled (restricted to specific people)"
                )
            else:
                changes_made.append("  - Link sharing: already off (no change)")
        else:
            if anyone_perms:
                await asyncio.to_thread(
                    service.permissions()
                    .update(
                        fileId=file_id,
                        permissionId=anyone_perms[0]["id"],
                        body={
                            "role": link_sharing,
                            "allowFileDiscovery": False,
                        },
                        supportsAllDrives=True,
                        fields="id, type, role",
                    )
                    .execute
                )
                changes_made.append(f"  - Link sharing: updated to '{link_sharing}'")
            else:
                await asyncio.to_thread(
                    service.permissions()
                    .create(
                        fileId=file_id,
                        body={
                            "type": "anyone",
                            "role": link_sharing,
                            "allowFileDiscovery": False,
                        },
                        supportsAllDrives=True,
                        fields="id, type, role",
                    )
                    .execute
                )
                changes_made.append(f"  - Link sharing: enabled as '{link_sharing}'")

    output_parts.append("Changes:")
    if changes_made:
        output_parts.extend(changes_made)
    else:
        output_parts.append("  - No changes (already configured)")
    output_parts.extend(["", f"View link: {file_metadata.get('webViewLink', 'N/A')}"])

    return "\n".join(output_parts)
