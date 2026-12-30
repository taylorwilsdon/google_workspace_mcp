"""
Batch Operation Manager

This module provides high-level batch operation management for Google Docs,
extracting complex validation and request building logic.
"""

import logging
import asyncio
from typing import Any, Union, Dict, List, Tuple

from gdocs.docs_anchors import (
    AnchorResolutionError,
    resolve_operation_anchor,
)
from gdocs.docs_helpers import (
    utf16_length,
    build_batch_update_body,
    suggestion_save_error,
    create_insert_text_request,
    create_delete_range_request,
    create_format_text_request,
    create_update_paragraph_style_request,
    create_update_table_cell_style_request,
    create_find_replace_request,
    create_insert_table_request,
    create_insert_page_break_request,
    create_insert_section_break_request,
    create_insert_image_request,
    create_insert_person_request,
    create_insert_date_request,
    create_dropdown_definition_request,
    create_insert_dropdown_request,
    create_bullet_list_request,
    create_delete_bullet_list_request,
    create_named_range_request,
    create_delete_named_range_request,
    create_replace_named_range_content_request,
    create_update_document_style_request,
    create_update_section_style_request,
    create_create_header_footer_request,
    create_insert_doc_tab_request,
    create_delete_doc_tab_request,
    create_update_doc_tab_request,
    create_insert_table_row_request,
    create_delete_table_row_request,
    create_insert_table_column_request,
    create_delete_table_column_request,
    create_merge_table_cells_request,
    create_unmerge_table_cells_request,
    create_update_table_column_properties_request,
    create_update_table_row_style_request,
    create_pin_table_header_rows_request,
    validate_operation,
)
from gdocs.managers.validation_manager import ValidationManager

logger = logging.getLogger(__name__)


def _first_document_tab(tabs: list) -> dict | None:
    """First documentTab anywhere in the tab tree."""
    for tab in tabs:
        if "documentTab" in tab:
            return tab["documentTab"]
        found = _first_document_tab(tab.get("childTabs", []))
        if found:
            return found
    return None


def _find_document_tab(tabs: list, target_tab_id: str) -> dict | None:
    """documentTab for a given tab ID, anywhere in the tab tree."""
    for tab in tabs:
        if tab.get("tabProperties", {}).get("tabId") == target_tab_id:
            return tab.get("documentTab")
        found = _find_document_tab(tab.get("childTabs", []), target_tab_id)
        if found:
            return found
    return None


def _target_document_tab(doc: dict[str, Any], tab_id: str | None) -> dict | None:
    """documentTab for tab_id, else the first tab, else a doc without tabs."""
    tabs = doc.get("tabs", [])
    if tab_id:
        return _find_document_tab(tabs, tab_id)
    return _first_document_tab(tabs) if tabs else doc


class BatchOperationManager:
    """
    High-level manager for Google Docs batch operations.

    Handles complex multi-operation requests including:
    - Operation validation and request building
    - Batch execution with proper error handling
    - Operation result processing and reporting
    """

    def __init__(self, service):
        """
        Initialize the batch operation manager.

        Args:
            service: Google Docs API service instance
        """
        self.service = service
        self.validation_manager = ValidationManager()

    async def execute_batch_operations(
        self,
        document_id: str,
        operations: list[dict[str, Any]],
        write_mode: str = "EDIT",
    ) -> tuple[bool, str, dict[str, Any]]:
        """
        Execute multiple document operations in a single atomic batch.

        This method extracts the complex logic from batch_update_doc tool function.

        Args:
            document_id: ID of the document to update
            operations: List of operation dictionaries
            write_mode: "EDIT" applies the changes; "SUGGEST" records them as
                suggested edits

        Returns:
            Tuple of (success, message, metadata)
        """
        logger.info(f"Executing batch operations on document {document_id}")
        logger.info(f"Operations count: {len(operations)}")

        if not operations:
            return (
                False,
                "No operations provided. Please provide at least one operation.",
                {},
            )

        try:
            # Anchor resolution rewrites locations and order; leave caller data intact.
            operations = [dict(op) for op in operations]
            anchor_error = await self._resolve_semantic_anchors(document_id, operations)
            if anchor_error:
                return False, anchor_error, {}

            preflight_error = await self._preflight_create_header_footer_operations(
                document_id, operations
            )
            if preflight_error:
                return False, preflight_error, {}

            # Validate and build requests
            requests, operation_descriptions = await self._validate_and_build_requests(
                operations
            )

            if not requests:
                return False, "No valid requests could be built from operations", {}

            revision_before = await self._get_revision_id(document_id)

            # Execute the batch
            result = await self._execute_batch_requests(
                document_id, requests, write_mode
            )

            save_error = suggestion_save_error(result, write_mode)
            if save_error:
                return False, save_error, {}

            # Process results
            metadata = {
                "operations_count": len(operations),
                "requests_count": len(requests),
                "replies_count": len(result.get("replies", [])),
                "operation_summary": operation_descriptions[:5],  # First 5 operations
            }

            metadata["revision_before"] = revision_before

            # One post-batch read serves both the document length (for chaining)
            # and the affected-range snapshot (so the caller can see what the
            # write actually produced without a second verification call).
            try:
                doc = await asyncio.to_thread(
                    self.service.documents()
                    .get(
                        documentId=document_id,
                        includeTabsContent=True,
                        fields="revisionId,tabs",
                    )
                    .execute
                )
                metadata["revision_after"] = doc.get("revisionId")
                targets = {}
                for op in operations:
                    key = (op.get("tab_id"), op.get("segment_id"))
                    targets.setdefault(key, []).append(op)
                target_ranges = []
                for (tab_id, segment_id), target_ops in targets.items():
                    segment = self._target_segment(doc, tab_id, segment_id)
                    content = segment.get("content", []) if segment is not None else []
                    target = {
                        "tab_id": tab_id,
                        "segment_id": segment_id,
                        "document_length": (
                            (content[-1].get("endIndex", 0) if content else 1)
                            if segment is not None
                            else None
                        ),
                    }
                    affected = self._affected_range(target_ops)
                    if affected and segment is not None:
                        target["affected_range"] = self._snapshot_range(
                            content, *affected
                        )
                    target_ranges.append(target)
                metadata["target_ranges"] = target_ranges
                # Preserve the existing fields only when there is one coordinate space.
                if len(target_ranges) == 1:
                    metadata.update(target_ranges[0])
            except Exception:
                metadata["document_length"] = None

            # Extract new tab IDs from insert_doc_tab replies
            created_tabs = self._extract_created_tabs(result)
            if created_tabs:
                metadata["created_tabs"] = created_tabs

            dropdown_results = self._extract_dropdown_results(requests, result)
            if dropdown_results:
                metadata["dropdown_results"] = dropdown_results

            summary = self._build_operation_summary(operation_descriptions)
            msg = f"Successfully executed {len(operations)} operations ({summary})"
            if write_mode == "SUGGEST":
                msg += " as suggested edits"
            if created_tabs:
                tab_info = ", ".join(
                    f"'{t['title']}' (tab_id: {t['tab_id']})" for t in created_tabs
                )
                msg += f". Created tabs: {tab_info}"

            replace_verb = (
                "Suggested replacing" if write_mode == "SUGGEST" else "Replaced"
            )
            for request, reply in zip(requests, result.get("replies", [])):
                if "replaceAllText" in request:
                    count = reply.get("replaceAllText", {}).get("occurrencesChanged", 0)
                    find_text = request["replaceAllText"]["containsText"]["text"]
                    msg += f". {replace_verb} {count} occurrence(s) of '{find_text}'"

            return True, msg, metadata

        except Exception as e:
            error_msg = self._rewrite_execution_error(str(e), operations)
            logger.error(f"Failed to execute batch operations: {error_msg}")
            return False, error_msg, {}

    ANCHOR_FIELDS = ("after_heading", "before_heading", "anchor_text")

    async def _resolve_semantic_anchors(
        self, document_id: str, operations: list[dict[str, Any]]
    ) -> str | None:
        """
        Rewrite semantic anchors into concrete indices before requests are built.

        Resolving here rather than in the caller means the index is computed from
        the document as it is at execution time, which is what makes an anchor
        safer than an index the caller computed earlier.
        """
        anchored = [
            op
            for op in operations
            if any(op.get(field) is not None for field in self.ANCHOR_FIELDS)
        ]
        if not anchored:
            return None

        for op in anchored:
            if op.get("type") not in {
                "insert_text",
                "insert_table",
                "insert_page_break",
                "insert_section_break",
                "insert_image",
                "insert_person",
                "insert_date",
                "insert_dropdown",
            }:
                return "Semantic anchors are supported only for insertion operations."
            valid, error = validate_operation(op)
            if not valid:
                return error
        if len(anchored) != len(operations):
            return (
                "Semantic anchors cannot be mixed with other operations in one batch. "
                "Submit anchored insertions separately so earlier mutations cannot "
                "invalidate their indices."
            )

        doc = await asyncio.to_thread(
            self.service.documents()
            .get(documentId=document_id, includeTabsContent=True)
            .execute
        )

        for op in anchored:
            body = self._target_segment(doc, op.get("tab_id"), op.get("segment_id"))
            if body is None:
                return (
                    f"Tab '{op.get('tab_id')}' or segment '{op.get('segment_id')}' "
                    f"not found in document {document_id}."
                )
            try:
                op["index"] = resolve_operation_anchor(
                    body,
                    after_heading=op.get("after_heading"),
                    before_heading=op.get("before_heading"),
                    anchor_text=op.get("anchor_text"),
                    anchor_position=op.get("anchor_position", "after"),
                )
            except AnchorResolutionError as e:
                return str(e)
            op["end_of_segment"] = False
            for field in self.ANCHOR_FIELDS:
                op.pop(field, None)
            op.pop("anchor_position", None)

        # Every operation is an anchored insertion into the pre-batch document.
        # Higher indices first avoid shifting later targets; reverse ties preserve
        # the caller's text order for multiple insertions at the same location.
        operations[:] = [
            op
            for _, op in sorted(
                enumerate(operations),
                key=lambda item: (item[1]["index"], item[0]),
                reverse=True,
            )
        ]
        return None

    @staticmethod
    def _target_segment(
        doc: dict[str, Any], tab_id: str | None, segment_id: str | None = None
    ) -> dict[str, Any] | None:
        """Select one tab and its body, header, footer or footnote coordinate space."""
        tab = _target_document_tab(doc, tab_id)
        if tab is None:
            return None
        if not segment_id:
            return tab.get("body", {})
        for kind in ("headers", "footers", "footnotes"):
            if segment_id in tab.get(kind, {}):
                return tab[kind][segment_id]
        return None

    async def _get_revision_id(self, document_id: str) -> str | None:
        """Document revision before the batch, for correlating with version history."""
        try:
            doc = await asyncio.to_thread(
                self.service.documents()
                .get(documentId=document_id, fields="revisionId")
                .execute
            )
            return doc.get("revisionId")
        except Exception:
            return None

    @staticmethod
    def _affected_range(
        operations: list[dict[str, Any]],
    ) -> tuple[int, int] | None:
        """
        Widest index range the operations targeted, or None when none is known.

        Indices come from the request as submitted, so this brackets where the
        edit was aimed; the snapshot then reports what is actually there now.
        """
        starts: list[int] = []
        ends: list[int] = []
        for op in operations:
            start = op.get("start_index")
            if start is None:
                start = op.get("index")
            if start is None:
                continue
            end = op.get("end_index")
            if end is None:
                end = start + utf16_length(op.get("text") or "")
            starts.append(start)
            ends.append(end)
        if not starts:
            return None
        return min(starts), max(ends)

    @staticmethod
    def _snapshot_range(
        body_content: list[dict[str, Any]], start: int, end: int
    ) -> list[dict[str, Any]]:
        """Per-paragraph style and list membership for paragraphs overlapping a range."""
        snapshot = []
        for element in body_content:
            paragraph = element.get("paragraph")
            if paragraph is None:
                continue
            elem_start = element.get("startIndex", 0)
            elem_end = element.get("endIndex", 0)
            if elem_end <= start or elem_start >= end:
                continue
            text = "".join(
                pe.get("textRun", {}).get("content", "")
                for pe in paragraph.get("elements", [])
            )
            snapshot.append(
                {
                    "start_index": elem_start,
                    "end_index": elem_end,
                    "named_style": paragraph.get("paragraphStyle", {}).get(
                        "namedStyleType"
                    ),
                    "in_list": "bullet" in paragraph,
                    "text_preview": text[:80],
                }
            )
            if len(snapshot) >= 20:
                break
        return snapshot

    async def _preflight_create_header_footer_operations(
        self, document_id: str, operations: list[dict[str, Any]]
    ) -> str | None:
        """
        Validate create_header_footer operations against the live document before
        sending low-level Docs API requests that often fail opaquely.
        """
        create_ops = [
            op for op in operations if op.get("type") == "create_header_footer"
        ]
        if not create_ops:
            return None

        doc = await asyncio.to_thread(
            self.service.documents()
            .get(documentId=document_id, includeTabsContent=True)
            .execute
        )

        style_field_map = {
            "header": {
                "DEFAULT": "defaultHeaderId",
                "FIRST_PAGE_ONLY": "firstPageHeaderId",
                "EVEN_PAGE": "evenPageHeaderId",
            },
            "footer": {
                "DEFAULT": "defaultFooterId",
                "FIRST_PAGE_ONLY": "firstPageFooterId",
                "EVEN_PAGE": "evenPageFooterId",
            },
        }

        for op in create_ops:
            tab = _target_document_tab(doc, op.get("tab_id"))
            if tab is None:
                return f"Tab '{op.get('tab_id')}' not found in document {document_id}."
            section_breaks: dict[int, dict[str, Any]] = {
                element.get("startIndex", 0): element["sectionBreak"]
                for element in tab.get("body", {}).get("content", [])
                if "sectionBreak" in element
            }
            section_type = op["section_type"]
            header_footer_type = op.get("header_footer_type", "DEFAULT")
            style_field = style_field_map[section_type][header_footer_type]
            section_break_index = op.get("section_break_index")

            if section_break_index is None:
                if tab.get("documentStyle", {}).get(style_field):
                    return (
                        "Batch operation failed: the requested header/footer already exists. "
                        "For normal header or footer text, use update_doc_headers_footers "
                        "instead of batch_update_doc with create_header_footer. "
                        "Reserve create_header_footer for advanced section-break layouts."
                    )
                continue

            if section_break_index not in section_breaks:
                available = sorted(section_breaks.keys())
                return (
                    "Batch operation failed: section_break_index must match an existing "
                    "section break start index from inspect_doc_structure.section_breaks[]. "
                    f"Got {section_break_index}. Available section break indices: {available or 'none'}. "
                    "For normal header/footer text, use update_doc_headers_footers instead."
                )

            if (
                section_breaks[section_break_index]
                .get("sectionStyle", {})
                .get(style_field)
            ):
                return (
                    "Batch operation failed: the requested section-scoped header/footer "
                    "already exists at that section break. Use inspect_doc_structure to "
                    "find real section breaks, or use update_doc_headers_footers for "
                    "ordinary header/footer text."
                )

        return None

    async def _validate_and_build_requests(
        self, operations: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """
        Validate operations and build API requests.

        Args:
            operations: List of operation dictionaries

        Returns:
            Tuple of (requests, operation_descriptions)
        """
        requests = []
        operation_descriptions = []

        for i, op in enumerate(operations):
            # Validate operation structure
            is_valid, error_msg = validate_operation(op)
            if not is_valid:
                raise ValueError(f"Operation {i + 1}: {error_msg}")

            op_type = op.get("type")

            try:
                # Build request based on operation type
                result = self._build_operation_request(op, op_type)

                # Handle both single request and list of requests
                if isinstance(result[0], list):
                    # Multiple requests (e.g., replace_text)
                    for req in result[0]:
                        requests.append(req)
                    operation_descriptions.append(result[1])
                elif result[0]:
                    # Single request
                    requests.append(result[0])
                    operation_descriptions.append(result[1])

            except KeyError as e:
                raise ValueError(
                    f"Operation {i + 1} ({op_type}) missing required field: {e}"
                )
            except Exception as e:
                raise ValueError(
                    f"Operation {i + 1} ({op_type}) failed validation: {str(e)}"
                )

        return requests, operation_descriptions

    def _build_operation_request(
        self, op: dict[str, Any], op_type: str
    ) -> Tuple[Union[Dict[str, Any], List[Dict[str, Any]]], str]:
        """
        Build a single operation request.

        Args:
            op: Operation dictionary
            op_type: Operation type

        Returns:
            Tuple of (request, description)
        """
        tab_id = op.get("tab_id")
        segment_id = op.get("segment_id")
        end_of_segment = op.get("end_of_segment", False)

        if op_type == "insert_text":
            request = create_insert_text_request(
                op.get("index"),
                op["text"],
                tab_id,
                segment_id=segment_id,
                end_of_segment=end_of_segment,
            )
            description = (
                f"insert text at end of segment '{segment_id or 'body'}'"
                if end_of_segment
                else f"insert text at {op['index']}"
            )

        elif op_type == "delete_text":
            request = create_delete_range_request(
                op["start_index"],
                op["end_index"],
                tab_id,
                segment_id=segment_id,
            )
            description = f"delete text {op['start_index']}-{op['end_index']}"

        elif op_type == "replace_text":
            delete_request = create_delete_range_request(
                op["start_index"],
                op["end_index"],
                tab_id,
                segment_id=segment_id,
            )
            insert_request = create_insert_text_request(
                op["start_index"],
                op["text"],
                tab_id,
                segment_id=segment_id,
            )
            request = [delete_request, insert_request]
            description = f"replace text {op['start_index']}-{op['end_index']} with '{op['text'][:20]}{'...' if len(op['text']) > 20 else ''}'"

        elif op_type == "format_text":
            request = create_format_text_request(
                op["start_index"],
                op["end_index"],
                op.get("bold"),
                op.get("italic"),
                op.get("underline"),
                op.get("strikethrough"),
                op.get("font_size"),
                op.get("font_family"),
                op.get("font_weight"),
                op.get("text_color"),
                op.get("background_color"),
                op.get("link_url"),
                op.get("clear_link"),
                op.get("baseline_offset"),
                op.get("small_caps"),
                tab_id,
                segment_id,
            )

            if not request:
                raise ValueError("No formatting options provided")

            format_changes = []
            for param, name in [
                ("bold", "bold"),
                ("italic", "italic"),
                ("underline", "underline"),
                ("strikethrough", "strikethrough"),
                ("font_size", "font size"),
                ("font_family", "font family"),
                ("font_weight", "font weight"),
                ("text_color", "text color"),
                ("background_color", "background color"),
                ("link_url", "link"),
                ("clear_link", "clear link"),
                ("baseline_offset", "baseline offset"),
                ("small_caps", "small caps"),
            ]:
                if op.get(param) is not None:
                    if param == "font_size":
                        value = f"{op[param]}pt"
                    elif param == "font_weight":
                        value = f"{op[param]}w"
                    else:
                        value = op[param]
                    format_changes.append(f"{name}: {value}")

            description = f"format text {op['start_index']}-{op['end_index']} ({', '.join(format_changes)})"

        elif op_type == "update_paragraph_style":
            request = create_update_paragraph_style_request(
                op["start_index"],
                op["end_index"],
                op.get("heading_level"),
                op.get("alignment"),
                op.get("line_spacing"),
                op.get("indent_first_line"),
                op.get("indent_start"),
                op.get("indent_end"),
                op.get("space_above"),
                op.get("space_below"),
                tab_id,
                op.get("named_style_type"),
                segment_id,
                op.get("direction"),
                op.get("keep_lines_together"),
                op.get("keep_with_next"),
                op.get("avoid_widow_and_orphan"),
                op.get("page_break_before"),
                op.get("spacing_mode"),
                op.get("shading_color"),
                op.get("border_edges"),
                op.get("border_color"),
                op.get("border_width"),
                op.get("border_padding"),
                op.get("border_dash"),
            )

            if not request:
                raise ValueError("No paragraph style options provided")

            _PT_PARAMS = {
                "indent_first_line",
                "indent_start",
                "indent_end",
                "space_above",
                "space_below",
                "border_width",
                "border_padding",
            }
            _SUFFIX = {
                "heading_level": lambda v: f"H{v}",
                "line_spacing": lambda v: f"{v}x",
            }

            style_changes = []
            for param, name in [
                ("heading_level", "heading"),
                ("alignment", "alignment"),
                ("line_spacing", "line spacing"),
                ("indent_first_line", "first line indent"),
                ("indent_start", "start indent"),
                ("indent_end", "end indent"),
                ("space_above", "space above"),
                ("space_below", "space below"),
                ("named_style_type", "named style"),
                ("direction", "direction"),
                ("keep_lines_together", "keep lines together"),
                ("keep_with_next", "keep with next"),
                ("avoid_widow_and_orphan", "avoid widow/orphan"),
                ("page_break_before", "page break before"),
                ("spacing_mode", "spacing mode"),
                ("shading_color", "shading"),
                ("border_edges", "border edges"),
                ("border_color", "border color"),
                ("border_width", "border width"),
                ("border_padding", "border padding"),
                ("border_dash", "border dash"),
            ]:
                if op.get(param) is not None:
                    raw = op[param]
                    fmt = _SUFFIX.get(param)
                    if fmt:
                        value = fmt(raw)
                    elif param in _PT_PARAMS:
                        value = f"{raw}pt"
                    else:
                        value = raw
                    style_changes.append(f"{name}: {value}")

            description = f"paragraph style {op['start_index']}-{op['end_index']} ({', '.join(style_changes)})"

        elif op_type == "update_table_cell_style":
            is_valid, error_msg = (
                self.validation_manager.validate_table_cell_style_params(
                    background_color=op.get("background_color"),
                    border_color=op.get("border_color"),
                    border_width=op.get("border_width"),
                    padding_top=op.get("padding_top"),
                    padding_bottom=op.get("padding_bottom"),
                    padding_left=op.get("padding_left"),
                    padding_right=op.get("padding_right"),
                    content_alignment=op.get("content_alignment"),
                    row_index=op.get("row_index"),
                    column_index=op.get("column_index"),
                    row_span=op.get("row_span"),
                    column_span=op.get("column_span"),
                    border_edges=op.get("border_edges"),
                )
            )
            if not is_valid:
                raise ValueError(error_msg)

            request = create_update_table_cell_style_request(
                table_start_index=op["table_start_index"],
                background_color=op.get("background_color"),
                border_color=op.get("border_color"),
                border_width=op.get("border_width"),
                padding_top=op.get("padding_top"),
                padding_bottom=op.get("padding_bottom"),
                padding_left=op.get("padding_left"),
                padding_right=op.get("padding_right"),
                content_alignment=op.get("content_alignment"),
                row_index=op.get("row_index"),
                column_index=op.get("column_index"),
                row_span=op.get("row_span"),
                column_span=op.get("column_span"),
                tab_id=tab_id,
                border_edges=op.get("border_edges"),
            )

            if not request:
                raise ValueError("No table cell style options provided")

            style_changes = []
            for param, name in [
                ("background_color", "background"),
                ("border_color", "border color"),
                ("border_width", "border width"),
                ("padding_top", "padding top"),
                ("padding_bottom", "padding bottom"),
                ("padding_left", "padding left"),
                ("padding_right", "padding right"),
                ("content_alignment", "content alignment"),
                ("border_edges", "border edges"),
            ]:
                if op.get(param) is not None:
                    value = (
                        f"{op[param]}pt"
                        if param
                        in (
                            "border_width",
                            "padding_top",
                            "padding_bottom",
                            "padding_left",
                            "padding_right",
                        )
                        else op[param]
                    )
                    style_changes.append(f"{name}: {value}")

            if op.get("row_index") is not None:
                row_span = op.get("row_span", 1)
                column_span = op.get("column_span", 1)
                target = (
                    f"row {op['row_index']}, column {op['column_index']}, "
                    f"span {row_span}x{column_span}"
                )
            else:
                target = "entire table"

            description = (
                f"table cell style at {op['table_start_index']} "
                f"({target}; {', '.join(style_changes)})"
            )

        elif op_type == "insert_table":
            request = create_insert_table_request(
                op.get("index"),
                op["rows"],
                op["columns"],
                tab_id,
                segment_id=segment_id,
                end_of_segment=end_of_segment,
            )
            description = (
                f"insert {op['rows']}x{op['columns']} table at end of segment '{segment_id or 'body'}'"
                if end_of_segment
                else f"insert {op['rows']}x{op['columns']} table at {op['index']}"
            )

        elif op_type == "insert_page_break":
            request = create_insert_page_break_request(
                op.get("index"), tab_id, end_of_segment=end_of_segment
            )
            description = (
                "insert page break at end of body"
                if end_of_segment
                else f"insert page break at {op['index']}"
            )

        elif op_type == "insert_section_break":
            request = create_insert_section_break_request(
                op.get("index"),
                op.get("section_type", "NEXT_PAGE"),
                end_of_segment=end_of_segment,
                tab_id=tab_id,
            )
            description = (
                f"insert {op.get('section_type', 'NEXT_PAGE')} section break at end of body"
                if end_of_segment
                else f"insert {op.get('section_type', 'NEXT_PAGE')} section break at {op.get('index')}"
            )

        elif op_type == "find_replace":
            request = create_find_replace_request(
                op["find_text"], op["replace_text"], op.get("match_case", False), tab_id
            )
            description = f"find/replace '{op['find_text']}' → '{op['replace_text']}'"

        elif op_type == "create_bullet_list":
            list_type = op.get("list_type", "UNORDERED")
            if list_type not in ("UNORDERED", "ORDERED", "CHECKBOX", "NONE"):
                raise ValueError(
                    f"Invalid list_type '{list_type}'. Must be 'UNORDERED', 'ORDERED', 'CHECKBOX', or 'NONE'"
                )
            if list_type == "NONE":
                request = create_delete_bullet_list_request(
                    op["start_index"], op["end_index"], tab_id, segment_id=segment_id
                )
                description = f"remove bullets {op['start_index']}-{op['end_index']}"
            else:
                request = create_bullet_list_request(
                    op["start_index"],
                    op["end_index"],
                    list_type,
                    op.get("nesting_level"),
                    op.get("paragraph_start_indices"),
                    tab_id,
                    op.get("bullet_preset"),
                    segment_id=segment_id,
                )
                if list_type == "UNORDERED":
                    style = "bulleted"
                elif list_type == "CHECKBOX":
                    style = "checkbox"
                else:
                    style = "numbered"
                description = (
                    f"create {style} list {op['start_index']}-{op['end_index']}"
                )
                if op.get("nesting_level"):
                    description += f" (nesting level {op['nesting_level']})"
                if op.get("bullet_preset"):
                    description += f" using {op['bullet_preset']}"

        elif op_type == "create_named_range":
            request = create_named_range_request(
                op["name"],
                op["start_index"],
                op["end_index"],
                tab_id=tab_id,
                segment_id=segment_id,
            )
            description = (
                f"create named range '{op['name']}' "
                f"{op['start_index']}-{op['end_index']}"
            )

        elif op_type == "replace_named_range_content":
            request = create_replace_named_range_content_request(
                op["text"],
                named_range_id=op.get("named_range_id"),
                named_range_name=op.get("named_range_name"),
                tab_id=tab_id,
            )
            target = op.get("named_range_id") or op.get("named_range_name")
            description = f"replace named range content for '{target}'"

        elif op_type == "delete_named_range":
            request = create_delete_named_range_request(
                named_range_id=op.get("named_range_id"),
                named_range_name=op.get("named_range_name"),
                tab_id=tab_id,
            )
            target = op.get("named_range_id") or op.get("named_range_name")
            description = f"delete named range '{target}'"

        elif op_type == "update_document_style":
            request = create_update_document_style_request(
                tab_id=tab_id,
                background_color=op.get("background_color"),
                margin_top=op.get("margin_top"),
                margin_bottom=op.get("margin_bottom"),
                margin_left=op.get("margin_left"),
                margin_right=op.get("margin_right"),
                margin_header=op.get("margin_header"),
                margin_footer=op.get("margin_footer"),
                page_width=op.get("page_width"),
                page_height=op.get("page_height"),
                page_number_start=op.get("page_number_start"),
                use_even_page_header_footer=op.get("use_even_page_header_footer"),
                use_first_page_header_footer=op.get("use_first_page_header_footer"),
                flip_page_orientation=op.get("flip_page_orientation"),
                document_mode=op.get("document_mode"),
            )
            if not request:
                raise ValueError("No document style options provided")
            description = "update document style"

        elif op_type == "update_section_style":
            request = create_update_section_style_request(
                op["start_index"],
                op["end_index"],
                tab_id=tab_id,
                margin_top=op.get("margin_top"),
                margin_bottom=op.get("margin_bottom"),
                margin_left=op.get("margin_left"),
                margin_right=op.get("margin_right"),
                margin_header=op.get("margin_header"),
                margin_footer=op.get("margin_footer"),
                page_number_start=op.get("page_number_start"),
                use_first_page_header_footer=op.get("use_first_page_header_footer"),
                flip_page_orientation=op.get("flip_page_orientation"),
                content_direction=op.get("content_direction"),
                column_count=op.get("column_count"),
                column_spacing=op.get("column_spacing"),
                column_separator_style=op.get("column_separator_style"),
            )
            if not request:
                raise ValueError("No section style options provided")
            description = f"update section style {op['start_index']}-{op['end_index']}"

        elif op_type == "create_header_footer":
            request = create_create_header_footer_request(
                op["section_type"],
                op.get("header_footer_type", "DEFAULT"),
                op.get("section_break_index"),
                tab_id,
            )
            description = f"create {op['section_type']} ({op.get('header_footer_type', 'DEFAULT')})"

        elif op_type == "insert_image":
            request = create_insert_image_request(
                op.get("index"),
                op["image_uri"],
                op.get("width"),
                op.get("height"),
                tab_id,
                segment_id=segment_id,
                end_of_segment=end_of_segment,
            )
            description = (
                f"insert image at end of segment '{segment_id or 'body'}'"
                if end_of_segment
                else f"insert image at {op.get('index')}"
            )

        elif op_type == "insert_person":
            request = create_insert_person_request(
                op.get("index"),
                op["email"],
                tab_id,
                segment_id=segment_id,
                end_of_segment=end_of_segment,
            )
            description = (
                f"mention {op['email']} at end of segment '{segment_id or 'body'}'"
                if end_of_segment
                else f"mention {op['email']} at {op.get('index')}"
            )

        elif op_type == "create_dropdown_definition":
            request = create_dropdown_definition_request(
                op["title"], op["options"], op.get("dropdown_definition_id"), tab_id
            )
            description = f"create dropdown definition '{op['title']}'"

        elif op_type == "insert_dropdown":
            request = create_insert_dropdown_request(
                op.get("index"),
                op["dropdown_definition_id"],
                op.get("selected_option_id"),
                tab_id,
                segment_id=segment_id,
                end_of_segment=end_of_segment,
            )
            description = f"insert dropdown '{op['dropdown_definition_id']}'"

        elif op_type == "insert_date":
            request = create_insert_date_request(
                op.get("index"),
                op["date"],
                op.get("date_format"),
                op.get("time_format"),
                op.get("timezone"),
                tab_id,
                segment_id=segment_id,
                end_of_segment=end_of_segment,
            )
            description = (
                f"date chip {op['date']} at end of segment '{segment_id or 'body'}'"
                if end_of_segment
                else f"date chip {op['date']} at {op.get('index')}"
            )

        elif op_type == "insert_doc_tab":
            request = create_insert_doc_tab_request(
                op["title"], op["index"], op.get("parent_tab_id")
            )
            description = f"insert tab '{op['title']}' at {op['index']}"
            if op.get("parent_tab_id"):
                description += f" under parent tab {op['parent_tab_id']}"

        elif op_type == "delete_doc_tab":
            request = create_delete_doc_tab_request(op["tab_id"])
            description = f"delete tab '{op['tab_id']}'"

        elif op_type == "update_doc_tab":
            request = create_update_doc_tab_request(op["tab_id"], op["title"])
            description = f"rename tab '{op['tab_id']}' to '{op['title']}'"

        elif op_type == "insert_table_row":
            request = create_insert_table_row_request(
                table_start_index=op["table_start_index"],
                row_index=op["row_index"],
                insert_below=op.get("insert_below", True),
                tab_id=tab_id,
            )
            direction = "below" if op.get("insert_below", True) else "above"
            description = f"insert row {direction} row {op['row_index']} in table at {op['table_start_index']}"

        elif op_type == "delete_table_row":
            request = create_delete_table_row_request(
                table_start_index=op["table_start_index"],
                row_index=op["row_index"],
                tab_id=tab_id,
            )
            description = (
                f"delete row {op['row_index']} from table at {op['table_start_index']}"
            )

        elif op_type == "insert_table_column":
            request = create_insert_table_column_request(
                table_start_index=op["table_start_index"],
                column_index=op["column_index"],
                insert_right=op.get("insert_right", True),
                tab_id=tab_id,
            )
            direction = "right of" if op.get("insert_right", True) else "left of"
            description = f"insert column {direction} column {op['column_index']} in table at {op['table_start_index']}"

        elif op_type == "delete_table_column":
            request = create_delete_table_column_request(
                table_start_index=op["table_start_index"],
                column_index=op["column_index"],
                tab_id=tab_id,
            )
            description = f"delete column {op['column_index']} from table at {op['table_start_index']}"

        elif op_type == "merge_table_cells":
            request = create_merge_table_cells_request(
                table_start_index=op["table_start_index"],
                row_index=op["row_index"],
                column_index=op["column_index"],
                row_span=op["row_span"],
                column_span=op["column_span"],
                tab_id=tab_id,
            )
            description = (
                f"merge cells at ({op['row_index']},{op['column_index']}) "
                f"span {op['row_span']}x{op['column_span']} in table at {op['table_start_index']}"
            )

        elif op_type == "unmerge_table_cells":
            request = create_unmerge_table_cells_request(
                table_start_index=op["table_start_index"],
                row_index=op["row_index"],
                column_index=op["column_index"],
                row_span=op["row_span"],
                column_span=op["column_span"],
                tab_id=tab_id,
            )
            description = (
                f"unmerge cells at ({op['row_index']},{op['column_index']}) "
                f"span {op['row_span']}x{op['column_span']} in table at {op['table_start_index']}"
            )

        elif op_type == "update_table_column_properties":
            request = create_update_table_column_properties_request(
                table_start_index=op["table_start_index"],
                column_indices=op["column_indices"],
                width=op.get("width"),
                width_type=op.get("width_type"),
                tab_id=tab_id,
            )

            if not request:
                raise ValueError(
                    "update_table_column_properties requires at least one of: width, width_type"
                )

            description = (
                f"update column properties for columns {op['column_indices']} "
                f"in table at {op['table_start_index']}"
            )

        elif op_type == "update_table_row_style":
            request = create_update_table_row_style_request(
                table_start_index=op["table_start_index"],
                row_indices=op["row_indices"],
                min_row_height=op.get("min_row_height"),
                tab_id=tab_id,
            )

            if not request:
                raise ValueError(
                    "update_table_row_style requires at least one of: min_row_height"
                )

            description = (
                f"update row style for rows {op['row_indices']} "
                f"in table at {op['table_start_index']}"
            )

        elif op_type == "pin_table_header_rows":
            request = create_pin_table_header_rows_request(
                table_start_index=op["table_start_index"],
                pinned_header_rows_count=op["pinned_header_rows_count"],
                tab_id=tab_id,
            )

            description = (
                f"pin {op['pinned_header_rows_count']} header row(s) "
                f"for table at {op['table_start_index']}"
            )

        else:
            supported_types = [
                "create_dropdown_definition",
                "insert_text",
                "delete_text",
                "replace_text",
                "format_text",
                "update_paragraph_style",
                "update_table_cell_style",
                "insert_table",
                "insert_page_break",
                "insert_section_break",
                "find_replace",
                "create_bullet_list",
                "create_named_range",
                "replace_named_range_content",
                "delete_named_range",
                "update_document_style",
                "update_section_style",
                "create_header_footer",
                "insert_image",
                "insert_person",
                "insert_date",
                "insert_dropdown",
                "insert_doc_tab",
                "delete_doc_tab",
                "update_doc_tab",
                "insert_table_row",
                "delete_table_row",
                "insert_table_column",
                "delete_table_column",
                "merge_table_cells",
                "unmerge_table_cells",
                "update_table_column_properties",
                "update_table_row_style",
                "pin_table_header_rows",
            ]
            raise ValueError(
                f"Unsupported operation type '{op_type}'. Supported: {', '.join(supported_types)}"
            )

        return request, description

    async def _execute_batch_requests(
        self,
        document_id: str,
        requests: list[dict[str, Any]],
        write_mode: str = "EDIT",
    ) -> dict[str, Any]:
        """
        Execute the batch requests against the Google Docs API.

        Args:
            document_id: Document ID
            requests: List of API requests
            write_mode: "EDIT" or "SUGGEST"

        Returns:
            API response
        """
        return await asyncio.to_thread(
            self.service.documents()
            .batchUpdate(
                documentId=document_id,
                body=build_batch_update_body(requests, write_mode),
            )
            .execute
        )

    def _extract_created_tabs(self, result: dict[str, Any]) -> list[dict[str, str]]:
        """
        Extract tab IDs from insert_doc_tab replies in the batchUpdate response.

        Args:
            result: The batchUpdate API response

        Returns:
            List of dicts with tab_id and title for each created tab
        """
        created_tabs = []
        for reply in result.get("replies", []):
            # Google's Docs API returns the result under "addDocumentTab"
            # matching the request field name. Accept "createDocumentTab" too
            # in case the API surfaces that key in some legacy or future branch.
            for key in ("addDocumentTab", "createDocumentTab"):
                if key in reply:
                    props = reply[key].get("tabProperties", {})
                    tab_id = props.get("tabId")
                    title = props.get("title", "")
                    if tab_id:
                        created_tabs.append({"tab_id": tab_id, "title": title})
                    break
        return created_tabs

    @staticmethod
    def _extract_dropdown_results(
        requests: list[dict[str, Any]], result: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """IDs of each created dropdown definition and inserted chip, in request order."""
        results = []
        for request, reply in zip(requests, result.get("replies", [])):
            if "createDropdownDefinition" in reply:
                definition = reply["createDropdownDefinition"].get(
                    "dropdownDefinition", {}
                )
                options = definition.get("dropdownDefinitionProperties", {}).get(
                    "options", []
                )
                results.append(
                    {
                        "title": request["createDropdownDefinition"][
                            "dropdownDefinition"
                        ]["dropdownDefinitionProperties"]["title"],
                        "dropdown_definition_id": definition.get(
                            "dropdownDefinitionId"
                        ),
                        "tab_id": request["createDropdownDefinition"].get("tabId"),
                        "options": [
                            {
                                "option_id": option.get("optionId"),
                                "display_value": option.get("displayValue"),
                            }
                            for option in options
                        ],
                    }
                )
            elif "insertDropdown" in reply:
                payload = request["insertDropdown"]
                location = payload.get(
                    "location", payload.get("endOfSegmentLocation", {})
                )
                chip = reply["insertDropdown"].get("dropdown", {})
                results.append(
                    {
                        "dropdown_id": chip.get("dropdownId"),
                        "dropdown_definition_id": payload["dropdownDefinitionId"],
                        "selected_option_id": chip.get("dropdownProperties", {}).get(
                            "selectedOptionId"
                        ),
                        "tab_id": location.get("tabId"),
                    }
                )
        return results

    def _build_operation_summary(self, operation_descriptions: list[str]) -> str:
        """
        Build a concise summary of operations performed.

        Args:
            operation_descriptions: List of operation descriptions

        Returns:
            Summary string
        """
        if not operation_descriptions:
            return "no operations"

        summary_items = operation_descriptions[:3]  # Show first 3 operations
        summary = ", ".join(summary_items)

        if len(operation_descriptions) > 3:
            remaining = len(operation_descriptions) - 3
            summary += f" and {remaining} more operation{'s' if remaining > 1 else ''}"

        return summary

    def _rewrite_execution_error(
        self, error_msg: str, operations: list[dict[str, Any]]
    ) -> str:
        """
        Rewrite common API failures into actionable guidance for tool callers.
        """
        lowered = error_msg.lower()
        requested_header_footer_creation = any(
            op.get("type") == "create_header_footer" for op in operations
        )

        if (
            requested_header_footer_creation
            and "already exists" in lowered
            and ("createheader" in lowered or "createfooter" in lowered)
        ):
            return (
                "Batch operation failed: the requested header/footer already exists. "
                "For normal header or footer text, use update_doc_headers_footers "
                "instead of batch_update_doc with create_header_footer. "
                "Reserve create_header_footer for advanced section-break layouts."
            )

        return f"Batch operation failed: {error_msg}"

    def get_supported_operations(self) -> dict[str, Any]:
        """
        Get information about supported batch operations.

        Returns:
            Dictionary with supported operation types and their required parameters
        """
        return {
            "supported_operations": {
                "insert_text": {
                    "required": ["index", "text"],
                    "description": "Insert text at specified index",
                },
                "delete_text": {
                    "required": ["start_index", "end_index"],
                    "description": "Delete text in specified range",
                },
                "replace_text": {
                    "required": ["start_index", "end_index", "text"],
                    "description": "Replace text in range with new text",
                },
                "format_text": {
                    "required": ["start_index", "end_index"],
                    "optional": [
                        "bold",
                        "italic",
                        "underline",
                        "strikethrough",
                        "font_size",
                        "font_family",
                        "font_weight",
                        "text_color",
                        "background_color",
                        "link_url",
                        "clear_link",
                        "baseline_offset",
                        "small_caps",
                        "segment_id",
                        "tab_id",
                    ],
                    "description": "Apply formatting to text range",
                },
                "update_paragraph_style": {
                    "required": ["start_index", "end_index"],
                    "optional": [
                        "heading_level",
                        "alignment",
                        "line_spacing",
                        "indent_first_line",
                        "indent_start",
                        "indent_end",
                        "space_above",
                        "space_below",
                        "named_style_type",
                        "direction",
                        "keep_lines_together",
                        "keep_with_next",
                        "avoid_widow_and_orphan",
                        "page_break_before",
                        "spacing_mode",
                        "shading_color",
                        "border_edges",
                        "border_color",
                        "border_width",
                        "border_padding",
                        "border_dash",
                        "segment_id",
                        "tab_id",
                    ],
                    "description": "Apply paragraph-level styling (headings, named styles like TITLE/SUBTITLE, alignment, spacing, indentation)",
                },
                "update_table_cell_style": {
                    "required": ["table_start_index"],
                    "optional": [
                        "background_color",
                        "border_color",
                        "border_width",
                        "padding_top",
                        "padding_bottom",
                        "padding_left",
                        "padding_right",
                        "content_alignment",
                        "row_index",
                        "column_index",
                        "row_span",
                        "column_span",
                        "border_edges",
                    ],
                    "description": "Apply table cell styling to an entire table or a targeted cell range",
                },
                "insert_table": {
                    "required": ["rows", "columns"],
                    "optional": ["index", "end_of_segment", "segment_id", "tab_id"],
                    "description": "Insert table at specified index or end of a segment",
                },
                "insert_page_break": {
                    "required": [],
                    "optional": ["index", "end_of_segment", "tab_id"],
                    "description": "Insert page break at specified index or end of body",
                },
                "insert_section_break": {
                    "required": [],
                    "optional": ["index", "end_of_segment", "section_type"],
                    "description": "Insert a CONTINUOUS or NEXT_PAGE section break",
                },
                "find_replace": {
                    "required": ["find_text", "replace_text"],
                    "optional": ["match_case"],
                    "description": "Find and replace text throughout document",
                },
                "create_bullet_list": {
                    "required": ["start_index", "end_index"],
                    "optional": [
                        "list_type",
                        "nesting_level",
                        "paragraph_start_indices",
                        "bullet_preset",
                    ],
                    "description": "Apply or remove native bullet/numbered/checklist formatting (list_type: UNORDERED, ORDERED, CHECKBOX, or NONE to remove; nesting_level: 0-8)",
                },
                "create_named_range": {
                    "required": ["name", "start_index", "end_index"],
                    "optional": ["tab_id", "segment_id"],
                    "description": "Create a named range anchor over a range",
                },
                "replace_named_range_content": {
                    "required": ["text"],
                    "optional": ["named_range_id", "named_range_name", "tab_id"],
                    "description": "Replace the content of one or more named ranges",
                },
                "delete_named_range": {
                    "required": [],
                    "optional": ["named_range_id", "named_range_name", "tab_id"],
                    "description": "Delete a named range by ID or name",
                },
                "update_document_style": {
                    "required": [],
                    "optional": [
                        "background_color",
                        "margin_top",
                        "margin_bottom",
                        "margin_left",
                        "margin_right",
                        "margin_header",
                        "margin_footer",
                        "page_width",
                        "page_height",
                        "page_number_start",
                        "use_even_page_header_footer",
                        "use_first_page_header_footer",
                        "flip_page_orientation",
                        "document_mode",
                        "tab_id",
                    ],
                    "description": "Update document-level layout settings such as margins, page size, headers/footers, and background",
                },
                "update_section_style": {
                    "required": ["start_index", "end_index"],
                    "optional": [
                        "margin_top",
                        "margin_bottom",
                        "margin_left",
                        "margin_right",
                        "margin_header",
                        "margin_footer",
                        "page_number_start",
                        "use_first_page_header_footer",
                        "flip_page_orientation",
                        "content_direction",
                        "column_count",
                        "column_spacing",
                        "column_separator_style",
                    ],
                    "description": "Update section-specific layout such as margins, pagination, orientation, and columns",
                },
                "create_header_footer": {
                    "required": ["section_type"],
                    "optional": ["header_footer_type", "section_break_index"],
                    "description": "Create a header or footer, optionally tied to a section break",
                },
                "insert_image": {
                    "required": ["image_uri"],
                    "optional": [
                        "index",
                        "end_of_segment",
                        "segment_id",
                        "tab_id",
                        "width",
                        "height",
                    ],
                    "description": "Insert an inline image at a location or at the end of a segment",
                },
                "insert_person": {
                    "required": ["email"],
                    "optional": ["index", "end_of_segment", "segment_id", "tab_id"],
                    "description": "Insert a person @mention smart chip",
                },
                "create_dropdown_definition": {
                    "required": ["title", "options"],
                    "optional": ["dropdown_definition_id", "tab_id"],
                    "description": "Create a reusable native dropdown definition in a tab",
                },
                "insert_dropdown": {
                    "required": ["dropdown_definition_id"],
                    "optional": [
                        "selected_option_id",
                        "index",
                        "end_of_segment",
                        "segment_id",
                        "tab_id",
                        "after_heading",
                        "before_heading",
                        "anchor_text",
                        "anchor_position",
                    ],
                    "description": "Insert a native dropdown chip using an existing definition",
                },
                "insert_date": {
                    "required": ["date"],
                    "optional": [
                        "index",
                        "end_of_segment",
                        "segment_id",
                        "tab_id",
                        "date_format",
                        "time_format",
                        "timezone",
                    ],
                    "description": "Insert a date smart chip",
                },
                "insert_doc_tab": {
                    "required": ["title", "index"],
                    "description": "Insert a new document tab with given title at specified index",
                },
                "delete_doc_tab": {
                    "required": ["tab_id"],
                    "description": "Delete a document tab by its ID",
                },
                "update_doc_tab": {
                    "required": ["tab_id", "title"],
                    "description": "Rename a document tab",
                },
                "insert_table_row": {
                    "required": ["table_start_index", "row_index"],
                    "optional": ["insert_below", "tab_id"],
                    "description": "Insert a row above or below a reference row in a table",
                },
                "delete_table_row": {
                    "required": ["table_start_index", "row_index"],
                    "optional": ["tab_id"],
                    "description": "Delete a row from a table",
                },
                "insert_table_column": {
                    "required": ["table_start_index", "column_index"],
                    "optional": ["insert_right", "tab_id"],
                    "description": "Insert a column to the left or right of a reference column in a table",
                },
                "delete_table_column": {
                    "required": ["table_start_index", "column_index"],
                    "optional": ["tab_id"],
                    "description": "Delete a column from a table",
                },
                "merge_table_cells": {
                    "required": [
                        "table_start_index",
                        "row_index",
                        "column_index",
                        "row_span",
                        "column_span",
                    ],
                    "optional": ["tab_id"],
                    "description": "Merge a rectangular range of cells in a table",
                },
                "unmerge_table_cells": {
                    "required": [
                        "table_start_index",
                        "row_index",
                        "column_index",
                        "row_span",
                        "column_span",
                    ],
                    "optional": ["tab_id"],
                    "description": "Unmerge cells in a table that were previously merged",
                },
                "update_table_column_properties": {
                    "required": ["table_start_index", "column_indices"],
                    "optional": ["width", "width_type", "tab_id"],
                    "description": "Update column width and width type for specified columns in a table",
                },
                "update_table_row_style": {
                    "required": ["table_start_index", "row_indices"],
                    "optional": ["min_row_height", "tab_id"],
                    "description": "Update row style for specified rows in a table (minimum row height)",
                },
                "pin_table_header_rows": {
                    "required": ["table_start_index", "pinned_header_rows_count"],
                    "optional": ["tab_id"],
                    "description": "Pin (repeat) the leading N rows of a table as a header on every page",
                },
            },
            "example_operations": [
                {"type": "insert_text", "index": 1, "text": "Hello World"},
                {
                    "type": "format_text",
                    "start_index": 1,
                    "end_index": 12,
                    "bold": True,
                },
                {"type": "insert_table", "index": 20, "rows": 2, "columns": 3},
                {
                    "type": "update_paragraph_style",
                    "start_index": 1,
                    "end_index": 20,
                    "heading_level": 1,
                    "alignment": "CENTER",
                },
            ],
        }
