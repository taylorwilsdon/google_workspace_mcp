"""
Google Drive MCP resources, prompts and argument completions.

None of these are tools, so they add nothing to the tool list.
"""

import logging
from typing import Any, Dict, List, Optional

from fastmcp.resources import ResourceResult

from auth.service_decorator import require_google_service
from core.completions import MAX_COMPLETION_VALUES, register_completer
from core.server import server
from core.tool_registry import backed_by_tool
from core.utils import handle_http_errors
from gdrive.drive_helpers import (
    complete_drive_file_ids,
    read_drive_file_resource,
    review_document_prompt,
    tool_result_text,
)
from gdrive.drive_tools import get_drive_file_content

logger = logging.getLogger(__name__)

DRIVE_FILE_URI = "gdrive://files/{file_id}"


@server.resource(
    DRIVE_FILE_URI,
    name="drive_file",
    title="Google Drive File",
    description=(
        "Content of a Drive file. Google Docs and Slides are exported as plain "
        "text, Sheets as CSV (first sheet) and Drawings as PNG; other files keep "
        "their MIME type, binary ones as a blob."
    ),
)
@backed_by_tool("get_drive_file_content")
@handle_http_errors("drive_file_resource", is_read_only=True, service_type="drive")
@require_google_service("drive", "drive_read")
async def drive_file_resource(
    service, file_id: str, user_google_email: Optional[str] = None
) -> ResourceResult:
    logger.info(f"[drive_file_resource] Reading file {file_id}")
    return await read_drive_file_resource(service, file_id)


@server.prompt(
    name="review_document",
    title="Review Document",
    description="Review a Drive document (Doc, PDF, Office file) and suggest fixes.",
)
@backed_by_tool("get_drive_file_content")
async def review_document(file_id: str, focus: str = "") -> str:
    content = await get_drive_file_content(file_id=file_id, full_content=False)
    return review_document_prompt(tool_result_text(content), focus)


@require_google_service("drive", "drive_read")
async def _complete_file_id(
    service,
    value: str,
    arguments: Dict[str, Any],
    user_google_email: Optional[str] = None,
) -> List[str]:
    return await complete_drive_file_ids(service, value, MAX_COMPLETION_VALUES)


register_completer([DRIVE_FILE_URI, "review_document"], "file_id", _complete_file_id)
