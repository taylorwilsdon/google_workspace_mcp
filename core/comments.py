"""
Core Comments Module

This module provides reusable comment management functions for Google Workspace applications.
All Google Workspace apps (Docs, Sheets, Slides) use the Drive API for comment operations.
"""

import logging
import asyncio
import os
from typing import Awaitable, Callable, Optional

from mcp.types import ToolAnnotations

from auth.service_decorator import require_google_service, require_multiple_services
from core.server import server
from core.utils import UserInputError, handle_http_errors

logger = logging.getLogger(__name__)


READ_COMMENT_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)

MANAGE_COMMENT_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)


async def _manage_comment_dispatch(
    service,
    app_name: str,
    file_id: str,
    action: str,
    comment_content: Optional[str] = None,
    comment_id: Optional[str] = None,
    cell: Optional[str] = None,
    sheets_service=None,
    insert_cell_comment: Optional[Callable[..., Awaitable[str]]] = None,
    anchor_text: Optional[str] = None,
    tab_id: Optional[str] = None,
    docs_service=None,
    insert_anchored_comment: Optional[Callable[..., Awaitable[dict]]] = None,
) -> str:
    """Route comment management actions to the appropriate implementation."""
    action_lower = action.lower().strip()
    anchor_text = anchor_text or None
    tab_id = tab_id or None
    if anchor_text is not None and not anchor_text.strip():
        raise UserInputError("anchor_text must not be empty")
    if cell and action_lower in ("reply", "resolve", "update", "delete"):
        raise ValueError("cell is only supported for the create action")
    if (anchor_text or tab_id) and action_lower in (
        "reply",
        "resolve",
        "update",
        "delete",
    ):
        raise UserInputError(
            "anchor_text and tab_id are only supported for the create action"
        )
    if tab_id and not anchor_text:
        raise UserInputError("tab_id requires anchor_text")
    if action_lower == "create":
        if not comment_content:
            raise ValueError("comment_content is required for create action")
        if cell:
            if insert_cell_comment is None:
                raise ValueError("insert_cell_comment is required for cell comments")
            return await _create_cell_comment_impl(
                insert_cell_comment, sheets_service, file_id, cell, comment_content
            )
        if anchor_text:
            if insert_anchored_comment is None:
                raise ValueError(
                    "insert_anchored_comment is required for anchored comments"
                )
            return await _create_anchored_comment_impl(
                insert_anchored_comment,
                docs_service,
                file_id,
                anchor_text,
                comment_content,
                tab_id,
            )
        return await _create_comment_impl(service, app_name, file_id, comment_content)
    elif action_lower == "reply":
        if not comment_id or not comment_content:
            raise ValueError(
                "comment_id and comment_content are required for reply action"
            )
        return await _reply_to_comment_impl(
            service, app_name, file_id, comment_id, comment_content
        )
    elif action_lower == "resolve":
        if not comment_id:
            raise ValueError("comment_id is required for resolve action")
        return await _resolve_comment_impl(service, app_name, file_id, comment_id)
    elif action_lower == "update":
        if not comment_id or not comment_content:
            raise ValueError(
                "comment_id and comment_content are required for update action"
            )
        return await _update_comment_impl(
            service, app_name, file_id, comment_id, comment_content
        )
    elif action_lower == "delete":
        if not comment_id:
            raise ValueError("comment_id is required for delete action")
        return await _delete_comment_impl(service, app_name, file_id, comment_id)
    else:
        raise ValueError(
            f"Invalid action '{action_lower}'. Must be 'create', 'reply', "
            "'resolve', 'update', or 'delete'."
        )


def create_comment_tools(
    app_name: str,
    file_id_param: str,
    insert_cell_comment: Optional[Callable[..., Awaitable[str]]] = None,
    insert_anchored_comment: Optional[Callable[..., Awaitable[dict]]] = None,
):
    """
    Factory function to create comment management tools for a specific Google Workspace app.

    Args:
        app_name: Name of the app (e.g., "document", "spreadsheet", "presentation")
        file_id_param: Parameter name for the file ID (e.g., "document_id", "spreadsheet_id", "presentation_id")
        insert_cell_comment: Spreadsheet only; passed in because gsheets imports this module.
        insert_anchored_comment: Document only; passed in because gdocs imports this module.

    Returns:
        Dict containing the comment management functions with unique names
    """

    # --- Consolidated tools ---
    list_func_name = f"list_{app_name}_comments"
    manage_func_name = f"manage_{app_name}_comment"
    app_title = app_name.replace("_", " ").title()

    if file_id_param == "document_id":

        @require_google_service("drive", "drive_read")
        @handle_http_errors(list_func_name, is_read_only=True, service_type="drive")
        async def list_comments(
            service,
            user_google_email: str,
            document_id: str,
            max_comments: int | None = None,
        ) -> str:
            """List all comments from a Google Document (optional max_comments to limit results)."""
            return await _read_comments_impl(
                service, app_name, document_id, max_comments=max_comments
            )

        # Use full Drive scope so comment operations remain visible to collaborators.
        # The Docs API accepts it too, so anchored comments need no extra grant.
        @require_multiple_services(
            [
                {"service_type": "drive", "scopes": "drive", "param_name": "service"},
                {
                    "service_type": "docs",
                    "scopes": "drive",
                    "param_name": "docs_service",
                },
            ]
        )
        @handle_http_errors(manage_func_name, service_type="drive")
        async def manage_comment(
            service,
            docs_service,
            user_google_email: str,
            document_id: str,
            action: str,
            comment_content: Optional[str] = None,
            comment_id: Optional[str] = None,
            anchor_text: Optional[str] = None,
            tab_id: Optional[str] = None,
        ) -> str:
            """Manage comments on a Google Document.

            Actions:
              - create: Create a new comment. Requires comment_content. Pass
                anchor_text (literal text within one paragraph that occurs exactly
                once in the tab, table cells included) to anchor the comment to
                that text in the margin, as the Docs editor does; otherwise it is
                a document-level comment. tab_id picks the tab to search; the
                first tab by default.
              - reply: Reply to a comment. Requires comment_id and comment_content.
              - resolve: Resolve a comment. Requires comment_id.
              - update: Edit a comment's text. Requires comment_id and comment_content.
              - delete: Delete a comment. Requires comment_id.
            """
            return await _manage_comment_dispatch(
                service,
                app_name,
                document_id,
                action,
                comment_content,
                comment_id,
                anchor_text=anchor_text,
                tab_id=tab_id,
                docs_service=docs_service,
                insert_anchored_comment=insert_anchored_comment,
            )

    elif file_id_param == "spreadsheet_id":

        @require_google_service("drive", "drive_read")
        @handle_http_errors(list_func_name, is_read_only=True, service_type="drive")
        async def list_comments(
            service,
            user_google_email: str,
            spreadsheet_id: str,
            max_comments: int | None = None,
        ) -> str:
            """List all comments from a Google Spreadsheet (optional max_comments to limit results)."""
            return await _read_comments_impl(
                service, app_name, spreadsheet_id, max_comments=max_comments
            )

        # Use full Drive scope so comment operations remain visible to collaborators.
        # Sheets batchUpdate also accepts it, so cell comments need no extra grant.
        @require_multiple_services(
            [
                {"service_type": "drive", "scopes": "drive", "param_name": "service"},
                {
                    "service_type": "sheets",
                    "scopes": "drive",
                    "param_name": "sheets_service",
                },
            ]
        )
        @handle_http_errors(manage_func_name, service_type="drive")
        async def manage_comment(
            service,
            sheets_service,
            user_google_email: str,
            spreadsheet_id: str,
            action: str,
            comment_content: Optional[str] = None,
            comment_id: Optional[str] = None,
            cell: Optional[str] = None,
        ) -> str:
            """Manage comments on a Google Spreadsheet.

            Actions:
              - create: Create a new comment. Requires comment_content. Pass cell
                (A1 notation, e.g. 'Sheet1!B2'; defaults to the first sheet) to
                anchor it to a cell; otherwise it is a file-level comment.
              - reply: Reply to a comment. Requires comment_id and comment_content.
              - resolve: Resolve a comment. Requires comment_id.
              - update: Edit a comment's text. Requires comment_id and comment_content.
              - delete: Delete a comment. Requires comment_id.
            """
            return await _manage_comment_dispatch(
                service,
                app_name,
                spreadsheet_id,
                action,
                comment_content,
                comment_id,
                cell=cell,
                sheets_service=sheets_service,
                insert_cell_comment=insert_cell_comment,
            )

    elif file_id_param == "presentation_id":

        @require_google_service("drive", "drive_read")
        @handle_http_errors(list_func_name, is_read_only=True, service_type="drive")
        async def list_comments(
            service,
            user_google_email: str,
            presentation_id: str,
            max_comments: int | None = None,
        ) -> str:
            """List all comments from a Google Presentation (optional max_comments to limit results)."""
            return await _read_comments_impl(
                service, app_name, presentation_id, max_comments=max_comments
            )

        # Use full Drive scope so comment operations remain visible to collaborators.
        @require_google_service("drive", "drive")
        @handle_http_errors(manage_func_name, service_type="drive")
        async def manage_comment(
            service,
            user_google_email: str,
            presentation_id: str,
            action: str,
            comment_content: Optional[str] = None,
            comment_id: Optional[str] = None,
        ) -> str:
            """Manage comments on a Google Presentation.

            Actions:
              - create: Create a new comment. Requires comment_content.
                Note: The Drive API cannot anchor comments to arbitrary text;
                Slides comments are element-scoped via the API.
              - reply: Reply to a comment. Requires comment_id and comment_content.
              - resolve: Resolve a comment. Requires comment_id.
              - update: Edit a comment's text. Requires comment_id and comment_content.
              - delete: Delete a comment. Requires comment_id.
            """
            return await _manage_comment_dispatch(
                service, app_name, presentation_id, action, comment_content, comment_id
            )

    list_comments.__name__ = list_func_name
    manage_comment.__name__ = manage_func_name
    server.tool(
        title=f"List {app_title} Comments",
        annotations=READ_COMMENT_ANNOTATIONS,
    )(list_comments)
    server.tool(
        title=f"Manage {app_title} Comment",
        annotations=MANAGE_COMMENT_ANNOTATIONS,
    )(manage_comment)

    return {
        "list_comments": list_comments,
        "manage_comment": manage_comment,
    }


def _format_field(label: str, value: str) -> str:
    """Render a labeled value with continuation lines indented under the value.

    Comment text is free-form and may contain newlines; without the hanging
    indent a line such as "Author: ..." inside a comment body would be
    indistinguishable from a real field.
    """
    return label + ("\n" + " " * len(label)).join(value.splitlines())


async def _read_comments_impl(
    service, app_name: str, file_id: str, max_comments: int | None = None
) -> str:
    """Implementation for reading comments from any Google Workspace file."""
    logger.info(f"[read_{app_name}_comments] Reading comments for {app_name} {file_id}")

    if max_comments is not None and max_comments < 1:
        raise UserInputError("max_comments must be a positive integer.")
    if max_comments is None:
        try:
            max_comments = int(os.getenv("WORKSPACE_MCP_COMMENTS_MAX", "100"))
        except ValueError:
            max_comments = 100
        if max_comments < 1:
            max_comments = 100

    comments: list = []
    page_token: str | None = None
    cut = False

    while len(comments) < max_comments:
        remaining = max_comments - len(comments)
        page_size = min(100, remaining)

        kwargs: dict = {
            "fileId": file_id,
            "fields": "nextPageToken,comments(id,content,author,createdTime,modifiedTime,resolved,quotedFileContent,anchor,replies(content,author,id,createdTime,modifiedTime))",
            "pageSize": page_size,
        }
        if page_token is not None:
            kwargs["pageToken"] = page_token

        response = await asyncio.to_thread(service.comments().list(**kwargs).execute)

        page_comments = response.get("comments", [])
        take = min(len(page_comments), max_comments - len(comments))
        comments.extend(page_comments[:take])
        cut = cut or take < len(page_comments)

        page_token = response.get("nextPageToken")
        if not page_token or len(comments) >= max_comments:
            break

    if not comments:
        return f"No comments found in {app_name} {file_id}"

    if page_token or cut:
        found = f"the first {len(comments)} comments"
        limit = f" (limit {max_comments}; pass a larger max_comments for more)"
    else:
        found, limit = f"{len(comments)} comments", ""
    output = [f"Found {found} in {app_name} {file_id}{limit}:\n"]

    for comment in comments:
        author = comment.get("author", {}).get("displayName", "Unknown")
        content = comment.get("content", "")
        created = comment.get("createdTime", "")
        resolved = comment.get("resolved", False)
        comment_id = comment.get("id", "")
        status = " [RESOLVED]" if resolved else ""

        quoted_text = comment.get("quotedFileContent", {}).get("value", "")
        anchor = comment.get("anchor", "")

        output.append(f"Comment ID: {comment_id}")
        output.append(f"Author: {author}")
        output.append(f"Created: {created}{status}")
        if quoted_text:
            output.append(_format_field("Quoted text: ", quoted_text))
        if anchor:
            # Opaque, file-type specific; Slides lists element objectIds in `targets`.
            output.append(_format_field("Anchor: ", anchor))
        output.append(_format_field("Content: ", content))

        replies = comment.get("replies", [])
        if replies:
            output.append(f"  Replies ({len(replies)}):")
            for reply in replies:
                reply_author = reply.get("author", {}).get("displayName", "Unknown")
                reply_content = reply.get("content", "")
                reply_created = reply.get("createdTime", "")
                reply_id = reply.get("id", "")
                output.append(f"    Reply ID: {reply_id}")
                output.append(f"    Author: {reply_author}")
                output.append(f"    Created: {reply_created}")
                output.append(_format_field("    Content: ", reply_content))

        output.append("")  # Empty line between comments

    return "\n".join(output)


async def _create_comment_impl(
    service, app_name: str, file_id: str, comment_content: str
) -> str:
    """Implementation for creating a comment on any Google Workspace file.

    Note: Comments created via the Drive API appear as document-level comments;
    the Docs editor ignores Drive API anchors. For a Google Doc, pass anchor_text
    to manage_document_comment to create an anchored comment through the Docs API.
    """
    logger.info(f"[create_{app_name}_comment] Creating comment in {app_name} {file_id}")

    body = {"content": comment_content}

    comment = await asyncio.to_thread(
        service.comments()
        .create(
            fileId=file_id,
            body=body,
            fields="id,content,author,createdTime,modifiedTime",
        )
        .execute
    )

    comment_id = comment.get("id", "")
    author = comment.get("author", {}).get("displayName", "Unknown")
    created = comment.get("createdTime", "")

    return f"Comment created successfully!\nComment ID: {comment_id}\nAuthor: {author}\nCreated: {created}\n{_format_field('Content: ', comment_content)}"


async def _create_cell_comment_impl(
    insert_cell_comment: Callable[..., Awaitable[str]],
    sheets_service,
    spreadsheet_id: str,
    cell: str,
    comment_content: str,
) -> str:
    """Implementation for creating a cell-anchored comment on a spreadsheet."""
    logger.info(
        f"[create_spreadsheet_comment] Creating comment on {cell} in spreadsheet {spreadsheet_id}"
    )
    comment_id = await insert_cell_comment(
        sheets_service, spreadsheet_id, cell, comment_content
    )
    return f"Comment created successfully on {cell}!\nComment ID: {comment_id}\n{_format_field('Content: ', comment_content)}"


async def _create_anchored_comment_impl(
    insert_anchored_comment: Callable[..., Awaitable[dict]],
    docs_service,
    document_id: str,
    anchor_text: str,
    comment_content: str,
    tab_id: Optional[str] = None,
) -> str:
    """Implementation for creating a text-anchored comment on a document."""
    logger.info(
        f"[create_document_comment] Creating anchored comment in document {document_id}"
    )
    created = await insert_anchored_comment(
        docs_service, document_id, anchor_text, comment_content, tab_id
    )
    return (
        f"Comment created successfully, anchored to the text "
        f"(indices {created['start_index']}-{created['end_index']})!\n"
        f"Comment ID: {created['comment_id']}\n"
        f"{_format_field('Anchored text: ', created['quoted_text'])}\n"
        f"{_format_field('Content: ', comment_content)}"
    )


async def _reply_to_comment_impl(
    service, app_name: str, file_id: str, comment_id: str, reply_content: str
) -> str:
    """Implementation for replying to a comment on any Google Workspace file."""
    logger.info(
        f"[reply_to_{app_name}_comment] Replying to comment {comment_id} in {app_name} {file_id}"
    )

    body = {"content": reply_content}

    reply = await asyncio.to_thread(
        service.replies()
        .create(
            fileId=file_id,
            commentId=comment_id,
            body=body,
            fields="id,content,author,createdTime,modifiedTime",
        )
        .execute
    )

    reply_id = reply.get("id", "")
    author = reply.get("author", {}).get("displayName", "Unknown")
    created = reply.get("createdTime", "")

    return f"Reply posted successfully!\nReply ID: {reply_id}\nAuthor: {author}\nCreated: {created}\n{_format_field('Content: ', reply_content)}"


async def _resolve_comment_impl(
    service, app_name: str, file_id: str, comment_id: str
) -> str:
    """Implementation for resolving a comment on any Google Workspace file."""
    logger.info(
        f"[resolve_{app_name}_comment] Resolving comment {comment_id} in {app_name} {file_id}"
    )

    body = {"content": "This comment has been resolved.", "action": "resolve"}

    reply = await asyncio.to_thread(
        service.replies()
        .create(
            fileId=file_id,
            commentId=comment_id,
            body=body,
            fields="id,content,author,createdTime,modifiedTime",
        )
        .execute
    )

    reply_id = reply.get("id", "")
    author = reply.get("author", {}).get("displayName", "Unknown")
    created = reply.get("createdTime", "")

    return f"Comment {comment_id} has been resolved successfully.\nResolve reply ID: {reply_id}\nAuthor: {author}\nCreated: {created}"


async def _require_own_comment(service, file_id: str, comment_id: str) -> None:
    """Raise UserInputError unless the authenticated user wrote the comment."""
    comment = await asyncio.to_thread(
        service.comments()
        .get(fileId=file_id, commentId=comment_id, fields="author(me)")
        .execute
    )
    if not comment.get("author", {}).get("me"):
        raise UserInputError(
            f"Comment {comment_id} was written by another user; only its author "
            "can update or delete it."
        )


async def _update_comment_impl(
    service, app_name: str, file_id: str, comment_id: str, comment_content: str
) -> str:
    """Implementation for editing a comment on any Google Workspace file."""
    logger.info(
        f"[update_{app_name}_comment] Updating comment {comment_id} in {app_name} {file_id}"
    )
    await _require_own_comment(service, file_id, comment_id)

    comment = await asyncio.to_thread(
        service.comments()
        .update(
            fileId=file_id,
            commentId=comment_id,
            body={"content": comment_content},
            fields="id,content,author,modifiedTime",
        )
        .execute
    )

    author = comment.get("author", {}).get("displayName", "Unknown")
    modified = comment.get("modifiedTime", "")

    return f"Comment {comment_id} updated successfully!\nAuthor: {author}\nModified: {modified}\n{_format_field('Content: ', comment_content)}"


async def _delete_comment_impl(
    service, app_name: str, file_id: str, comment_id: str
) -> str:
    """Implementation for deleting a comment on any Google Workspace file."""
    logger.info(
        f"[delete_{app_name}_comment] Deleting comment {comment_id} in {app_name} {file_id}"
    )
    await _require_own_comment(service, file_id, comment_id)

    await asyncio.to_thread(
        service.comments().delete(fileId=file_id, commentId=comment_id).execute
    )

    return f"Comment {comment_id} deleted from {app_name} {file_id}."
