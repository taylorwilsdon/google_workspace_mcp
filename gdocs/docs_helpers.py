"""
Google Docs Helper Functions

This module provides utility functions for common Google Docs operations
to simplify the implementation of document editing tools.
"""

import asyncio
import logging
from contextlib import closing
from datetime import datetime, timezone as dt_timezone
from typing import Dict, Any, Optional, List
from zoneinfo import ZoneInfo

import google.auth.credentials
import google_auth_httplib2
import httplib2

from auth.google_auth import get_google_api_timeout

logger = logging.getLogger(__name__)

VALID_NAMED_STYLE_TYPES = (
    "NORMAL_TEXT",
    "TITLE",
    "SUBTITLE",
    "HEADING_1",
    "HEADING_2",
    "HEADING_3",
    "HEADING_4",
    "HEADING_5",
    "HEADING_6",
)

VALID_SUGGESTIONS_VIEW_MODES = (
    "DEFAULT_FOR_CURRENT_ACCESS",
    "SUGGESTIONS_INLINE",
    "PREVIEW_SUGGESTIONS_ACCEPTED",
    "PREVIEW_WITHOUT_SUGGESTIONS",
)

VALID_WRITE_MODES = (
    "EDIT",
    "SUGGEST",
)

VALID_TEXT_BASELINE_OFFSETS = (
    "NONE",
    "SUPERSCRIPT",
    "SUBSCRIPT",
)

VALID_PARAGRAPH_DIRECTIONS = (
    "LEFT_TO_RIGHT",
    "RIGHT_TO_LEFT",
)

VALID_PARAGRAPH_SPACING_MODES = (
    "NEVER_COLLAPSE",
    "COLLAPSE_LISTS",
)

VALID_DASH_STYLES = (
    "SOLID",
    "DOT",
    "DASH",
)

# Border edge name -> ParagraphStyle/TableCellStyle field. Paragraphs additionally
# support "between"; table cells do not.
PARAGRAPH_BORDER_EDGE_MAP = {
    "top": "borderTop",
    "bottom": "borderBottom",
    "left": "borderLeft",
    "right": "borderRight",
    "between": "borderBetween",
}

TABLE_BORDER_EDGE_MAP = {
    "top": "borderTop",
    "bottom": "borderBottom",
    "left": "borderLeft",
    "right": "borderRight",
}

VALID_SECTION_TYPES = (
    "CONTINUOUS",
    "NEXT_PAGE",
)

VALID_CONTENT_DIRECTIONS = (
    "LEFT_TO_RIGHT",
    "RIGHT_TO_LEFT",
)

VALID_COLUMN_SEPARATOR_STYLES = (
    "NONE",
    "BETWEEN_EACH_COLUMN",
)

VALID_DOCUMENT_MODES = (
    "PAGES",
    "PAGELESS",
)

VALID_BULLET_PRESETS = (
    "BULLET_DISC_CIRCLE_SQUARE",
    "BULLET_DIAMONDX_ARROW3D_SQUARE",
    "BULLET_CHECKBOX",
    "BULLET_ARROW_DIAMOND_DISC",
    "BULLET_STAR_CIRCLE_SQUARE",
    "BULLET_ARROW3D_CIRCLE_SQUARE",
    "BULLET_LEFTTRIANGLE_DIAMOND_DISC",
    "BULLET_DIAMONDX_HOLLOWDIAMOND_SQUARE",
    "BULLET_DIAMOND_CIRCLE_SQUARE",
    "NUMBERED_DECIMAL_ALPHA_ROMAN",
    "NUMBERED_DECIMAL_ALPHA_ROMAN_PARENS",
    "NUMBERED_DECIMAL_NESTED",
    "NUMBERED_UPPERALPHA_ALPHA_ROMAN",
    "NUMBERED_UPPERROMAN_UPPERALPHA_DECIMAL",
    "NUMBERED_ZERODECIMAL_ALPHA_ROMAN",
)


def validate_suggestions_view_mode(suggestions_view_mode: str) -> Optional[str]:
    """Return an error message when suggestions_view_mode is invalid."""
    if suggestions_view_mode in VALID_SUGGESTIONS_VIEW_MODES:
        return None

    return (
        "Error: suggestions_view_mode must be one of "
        f"{', '.join(VALID_SUGGESTIONS_VIEW_MODES)}, got '{suggestions_view_mode}'"
    )


def validate_write_mode(write_mode: str) -> Optional[str]:
    """Return an error message when write_mode is invalid."""
    if write_mode in VALID_WRITE_MODES:
        return None

    return (
        "Error: write_mode must be one of "
        f"{', '.join(VALID_WRITE_MODES)}, got '{write_mode}'"
    )


def build_batch_update_body(
    requests: List[Dict[str, Any]], write_mode: str = "EDIT"
) -> Dict[str, Any]:
    """Build a documents.batchUpdate body; SUGGEST records requests as suggestions."""
    body: Dict[str, Any] = {"requests": requests}
    if write_mode == "SUGGEST":
        body["writeControl"] = {"writeMode": "SUGGEST"}
    return body


def suggestion_save_error(result: Dict[str, Any], write_mode: str) -> Optional[str]:
    """Return an error when Docs reports a SUGGEST batch failed to save."""
    if write_mode != "SUGGEST":
        return None
    if result.get("commentUpdateState") != "ALL_FAILED_UNKNOWN_REASON":
        return None

    return (
        "Google Docs did not save these changes as suggestions "
        "(commentUpdateState=ALL_FAILED_UNKNOWN_REASON). The document may have "
        "been edited directly; check its version history before retrying, since "
        "retrying could duplicate the change."
    )


def _build_dimension(value: float, unit: str = "PT") -> Dict[str, Any]:
    """Build a Google Docs Dimension object."""
    return {"magnitude": value, "unit": unit}


def _build_optional_color(color: Optional[str], param_name: str) -> Dict[str, Any]:
    """Build a Google Docs OptionalColor object."""
    rgb = _normalize_color(color, param_name)
    return {"color": {"rgbColor": rgb}}


def _build_location(
    index: Optional[int] = None,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
    end_of_segment: bool = False,
) -> Dict[str, Any]:
    """Build a location or endOfSegmentLocation object."""
    if end_of_segment:
        location: Dict[str, Any] = {}
        if segment_id:
            location["segmentId"] = segment_id
        if tab_id:
            location["tabId"] = tab_id
        return {"endOfSegmentLocation": location}

    if index is None:
        raise ValueError("index is required unless end_of_segment=True")

    location = {"index": index}
    if segment_id:
        location["segmentId"] = segment_id
    if tab_id:
        location["tabId"] = tab_id
    return {"location": location}


def _build_range(
    start_index: int,
    end_index: int,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a Google Docs Range object."""
    range_obj = {"startIndex": start_index, "endIndex": end_index}
    if segment_id:
        range_obj["segmentId"] = segment_id
    if tab_id:
        range_obj["tabId"] = tab_id
    return range_obj


def _normalize_body_start_index(
    start_index: int,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
) -> int:
    """
    Normalize a start index for the main document body.

    The Docs API reserves body index 0 for the leading section break. A few
    public tools accept start_index=0 as a convenience alias for the first
    writable body position, so normalize that here before building requests.
    """
    if start_index == 0 and tab_id is None and segment_id is None:
        return 1
    return start_index


def _build_tabs_criteria(tab_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Build Docs tabsCriteria for operations that support tab-scoped selection."""
    if not tab_id:
        return None
    return {"tabIds": [tab_id]}


def _normalize_color(
    color: Optional[str], param_name: str
) -> Optional[Dict[str, float]]:
    """
    Normalize a user-supplied color into Docs API rgbColor format.

    Supports only hex strings in the form "#RRGGBB".
    """
    if color is None:
        return None

    if not isinstance(color, str):
        raise ValueError(f"{param_name} must be a hex string like '#RRGGBB'")

    if len(color) != 7 or not color.startswith("#"):
        raise ValueError(f"{param_name} must be a hex string like '#RRGGBB'")

    hex_color = color[1:]
    if any(c not in "0123456789abcdefABCDEF" for c in hex_color):
        raise ValueError(f"{param_name} must be a hex string like '#RRGGBB'")

    r = int(hex_color[0:2], 16) / 255
    g = int(hex_color[2:4], 16) / 255
    b = int(hex_color[4:6], 16) / 255
    return {"red": r, "green": g, "blue": b}


def build_text_style(
    bold: bool = None,
    italic: bool = None,
    underline: bool = None,
    strikethrough: bool = None,
    font_size: float = None,
    font_family: str = None,
    font_weight: int = None,
    text_color: str = None,
    background_color: str = None,
    link_url: str = None,
    clear_link: bool = None,
    baseline_offset: str = None,
    small_caps: bool = None,
) -> tuple[Dict[str, Any], list[str]]:
    """
    Build text style object for Google Docs API requests.

    Args:
        bold: Whether text should be bold
        italic: Whether text should be italic
        underline: Whether text should be underlined
        strikethrough: Whether text should be struck through
        font_size: Font size in points
        font_family: Font family name
        font_weight: Font weight (100-900 in steps of 100)
        text_color: Text color as hex string "#RRGGBB"
        background_color: Background (highlight) color as hex string "#RRGGBB"
        link_url: Hyperlink URL (http/https)
        clear_link: Remove hyperlink from the range when True
        baseline_offset: One of NONE, SUPERSCRIPT, SUBSCRIPT
        small_caps: Whether text should use small caps

    Returns:
        Tuple of (text_style_dict, list_of_field_names)
    """
    text_style = {}
    fields = []

    if bold is not None:
        text_style["bold"] = bold
        fields.append("bold")

    if italic is not None:
        text_style["italic"] = italic
        fields.append("italic")

    if underline is not None:
        text_style["underline"] = underline
        fields.append("underline")

    if strikethrough is not None:
        text_style["strikethrough"] = strikethrough
        fields.append("strikethrough")

    if font_size is not None:
        text_style["fontSize"] = {"magnitude": font_size, "unit": "PT"}
        fields.append("fontSize")

    if font_family is not None or font_weight is not None:
        weighted_font_family: Dict[str, Any] = {}
        if font_family is not None:
            weighted_font_family["fontFamily"] = font_family
        if font_weight is not None:
            weighted_font_family["weight"] = font_weight
        text_style["weightedFontFamily"] = weighted_font_family
        fields.append("weightedFontFamily")

    if text_color is not None:
        rgb = _normalize_color(text_color, "text_color")
        text_style["foregroundColor"] = {"color": {"rgbColor": rgb}}
        fields.append("foregroundColor")

    if background_color is not None:
        rgb = _normalize_color(background_color, "background_color")
        text_style["backgroundColor"] = {"color": {"rgbColor": rgb}}
        fields.append("backgroundColor")

    if link_url is not None and clear_link:
        raise ValueError("link_url and clear_link cannot both be provided")

    if link_url is not None:
        text_style["link"] = {"url": link_url}
        fields.append("link")
    elif clear_link is True:
        fields.append("link")

    if baseline_offset is not None:
        baseline_offset_upper = baseline_offset.upper()
        if baseline_offset_upper not in VALID_TEXT_BASELINE_OFFSETS:
            raise ValueError(
                f"baseline_offset must be one of: {', '.join(VALID_TEXT_BASELINE_OFFSETS)}"
            )
        text_style["baselineOffset"] = baseline_offset_upper
        fields.append("baselineOffset")

    if small_caps is not None:
        text_style["smallCaps"] = small_caps
        fields.append("smallCaps")

    return text_style, fields


def build_paragraph_style(
    heading_level: int = None,
    alignment: str = None,
    line_spacing: float = None,
    indent_first_line: float = None,
    indent_start: float = None,
    indent_end: float = None,
    space_above: float = None,
    space_below: float = None,
    named_style_type: Optional[str] = None,
    direction: Optional[str] = None,
    keep_lines_together: Optional[bool] = None,
    keep_with_next: Optional[bool] = None,
    avoid_widow_and_orphan: Optional[bool] = None,
    page_break_before: Optional[bool] = None,
    spacing_mode: Optional[str] = None,
    shading_color: Optional[str] = None,
    border_edges: Optional[List[str]] = None,
    border_color: Optional[str] = None,
    border_width: Optional[float] = None,
    border_padding: Optional[float] = None,
    border_dash: Optional[str] = None,
) -> tuple[Dict[str, Any], list[str]]:
    """
    Build paragraph style object for Google Docs API requests.

    Args:
        heading_level: Heading level 0-6 (0 = NORMAL_TEXT, 1-6 = HEADING_N)
        alignment: Text alignment - 'START', 'CENTER', 'END', or 'JUSTIFIED'
        line_spacing: Line spacing multiplier (1.0 = single, 2.0 = double)
        indent_first_line: First line indent in points
        indent_start: Left/start indent in points
        indent_end: Right/end indent in points
        space_above: Space above paragraph in points
        space_below: Space below paragraph in points
        named_style_type: Direct named style (TITLE, SUBTITLE, HEADING_1..6, NORMAL_TEXT).
                          Takes precedence over heading_level when both are provided.
        direction: Paragraph content direction - LEFT_TO_RIGHT or RIGHT_TO_LEFT
        keep_lines_together: Keep all lines of the paragraph together if possible
        keep_with_next: Keep paragraph with the next paragraph if possible
        avoid_widow_and_orphan: Avoid widows/orphans for the paragraph
        page_break_before: Always start paragraph on a new page
        spacing_mode: Paragraph spacing mode - NEVER_COLLAPSE or COLLAPSE_LISTS
        shading_color: Paragraph shading/background color as hex string "#RRGGBB"
        border_edges: Border edges to update; omit for all four outer edges
        border_color: Border color as hex string "#RRGGBB"
        border_width: Border width in points
        border_padding: Border padding in points
        border_dash: Border dash style (SOLID, DOT, or DASH)

    Returns:
        Tuple of (paragraph_style_dict, list_of_field_names)
    """
    paragraph_style = {}
    fields = []

    if border_edges is not None and not border_edges:
        raise ValueError("border_edges must contain at least one edge")

    if named_style_type is not None:
        if named_style_type not in VALID_NAMED_STYLE_TYPES:
            raise ValueError(
                f"Invalid named_style_type '{named_style_type}'. "
                f"Must be one of: {', '.join(VALID_NAMED_STYLE_TYPES)}"
            )
        paragraph_style["namedStyleType"] = named_style_type
        fields.append("namedStyleType")
    elif heading_level is not None:
        if heading_level < 0 or heading_level > 6:
            raise ValueError("heading_level must be between 0 (normal text) and 6")
        if heading_level == 0:
            paragraph_style["namedStyleType"] = "NORMAL_TEXT"
        else:
            paragraph_style["namedStyleType"] = f"HEADING_{heading_level}"
        fields.append("namedStyleType")

    if alignment is not None:
        valid_alignments = ["START", "CENTER", "END", "JUSTIFIED"]
        alignment_upper = alignment.upper()
        if alignment_upper not in valid_alignments:
            raise ValueError(
                f"Invalid alignment '{alignment}'. Must be one of: {valid_alignments}"
            )
        paragraph_style["alignment"] = alignment_upper
        fields.append("alignment")

    if line_spacing is not None:
        if line_spacing <= 0:
            raise ValueError("line_spacing must be positive")
        paragraph_style["lineSpacing"] = line_spacing * 100
        fields.append("lineSpacing")

    if indent_first_line is not None:
        paragraph_style["indentFirstLine"] = {
            "magnitude": indent_first_line,
            "unit": "PT",
        }
        fields.append("indentFirstLine")

    if indent_start is not None:
        paragraph_style["indentStart"] = {"magnitude": indent_start, "unit": "PT"}
        fields.append("indentStart")

    if indent_end is not None:
        paragraph_style["indentEnd"] = {"magnitude": indent_end, "unit": "PT"}
        fields.append("indentEnd")

    if space_above is not None:
        paragraph_style["spaceAbove"] = {"magnitude": space_above, "unit": "PT"}
        fields.append("spaceAbove")

    if space_below is not None:
        paragraph_style["spaceBelow"] = {"magnitude": space_below, "unit": "PT"}
        fields.append("spaceBelow")

    if direction is not None:
        direction_upper = direction.upper()
        if direction_upper not in VALID_PARAGRAPH_DIRECTIONS:
            raise ValueError(
                f"direction must be one of: {', '.join(VALID_PARAGRAPH_DIRECTIONS)}"
            )
        paragraph_style["direction"] = direction_upper
        fields.append("direction")

    if keep_lines_together is not None:
        paragraph_style["keepLinesTogether"] = keep_lines_together
        fields.append("keepLinesTogether")

    if keep_with_next is not None:
        paragraph_style["keepWithNext"] = keep_with_next
        fields.append("keepWithNext")

    if avoid_widow_and_orphan is not None:
        paragraph_style["avoidWidowAndOrphan"] = avoid_widow_and_orphan
        fields.append("avoidWidowAndOrphan")

    if page_break_before is not None:
        paragraph_style["pageBreakBefore"] = page_break_before
        fields.append("pageBreakBefore")

    if spacing_mode is not None:
        spacing_mode_upper = spacing_mode.upper()
        if spacing_mode_upper not in VALID_PARAGRAPH_SPACING_MODES:
            raise ValueError(
                f"spacing_mode must be one of: {', '.join(VALID_PARAGRAPH_SPACING_MODES)}"
            )
        paragraph_style["spacingMode"] = spacing_mode_upper
        fields.append("spacingMode")

    if shading_color is not None:
        paragraph_style["shading"] = {
            "backgroundColor": _build_optional_color(shading_color, "shading_color")
        }
        fields.append("shading")

    # ParagraphBorder requires color, width, padding and dashStyle all set.
    if (
        border_color is not None
        or border_width is not None
        or border_padding is not None
        or border_dash is not None
        or border_edges is not None
    ):
        dash = (border_dash or "SOLID").upper()
        if dash not in VALID_DASH_STYLES:
            raise ValueError(
                f"border_dash must be one of {', '.join(VALID_DASH_STYLES)}, got '{border_dash}'"
            )
        para_border = {
            "color": _build_optional_color(
                border_color if border_color is not None else "#000000",
                "border_color",
            ),
            "width": {
                "magnitude": border_width if border_width is not None else 1,
                "unit": "PT",
            },
            "padding": {
                "magnitude": border_padding if border_padding is not None else 4,
                "unit": "PT",
            },
            "dashStyle": dash,
        }
        edge_map = PARAGRAPH_BORDER_EDGE_MAP
        if border_edges is not None:
            selected = []
            for edge in border_edges:
                edge_key = str(edge).strip().lower()
                if edge_key not in edge_map:
                    raise ValueError(
                        f"border_edges entries must be one of {sorted(edge_map)}, got '{edge}'"
                    )
                selected.append(edge_map[edge_key])
        else:
            selected = ["borderTop", "borderBottom", "borderLeft", "borderRight"]
        for border_name in selected:
            paragraph_style[border_name] = dict(para_border)
            fields.append(border_name)

    return paragraph_style, fields


def build_document_style(
    background_color: Optional[str] = None,
    margin_top: Optional[float] = None,
    margin_bottom: Optional[float] = None,
    margin_left: Optional[float] = None,
    margin_right: Optional[float] = None,
    margin_header: Optional[float] = None,
    margin_footer: Optional[float] = None,
    page_width: Optional[float] = None,
    page_height: Optional[float] = None,
    page_number_start: Optional[int] = None,
    use_even_page_header_footer: Optional[bool] = None,
    use_first_page_header_footer: Optional[bool] = None,
    flip_page_orientation: Optional[bool] = None,
    document_mode: Optional[str] = None,
) -> tuple[Dict[str, Any], list[str]]:
    """Build a documentStyle object and explicit field mask."""
    document_style: Dict[str, Any] = {}
    fields: List[str] = []

    if background_color is not None:
        # DocumentStyle.background wraps an OptionalColor in a Background object.
        document_style["background"] = {
            "color": _build_optional_color(background_color, "background_color")
        }
        fields.append("background")

    for value, field_name in (
        (margin_top, "marginTop"),
        (margin_bottom, "marginBottom"),
        (margin_left, "marginLeft"),
        (margin_right, "marginRight"),
        (margin_header, "marginHeader"),
        (margin_footer, "marginFooter"),
    ):
        if value is not None:
            document_style[field_name] = _build_dimension(value)
            fields.append(field_name)

    if page_width is not None or page_height is not None:
        size: Dict[str, Any] = {}
        if page_width is not None:
            size["width"] = _build_dimension(page_width)
        if page_height is not None:
            size["height"] = _build_dimension(page_height)
        document_style["pageSize"] = size
        fields.append("pageSize")

    if page_number_start is not None:
        document_style["pageNumberStart"] = page_number_start
        fields.append("pageNumberStart")

    if use_even_page_header_footer is not None:
        document_style["useEvenPageHeaderFooter"] = use_even_page_header_footer
        fields.append("useEvenPageHeaderFooter")

    if use_first_page_header_footer is not None:
        document_style["useFirstPageHeaderFooter"] = use_first_page_header_footer
        fields.append("useFirstPageHeaderFooter")

    if flip_page_orientation is not None:
        document_style["flipPageOrientation"] = flip_page_orientation
        fields.append("flipPageOrientation")

    if document_mode is not None:
        document_mode_upper = document_mode.upper()
        if document_mode_upper not in VALID_DOCUMENT_MODES:
            raise ValueError(
                f"document_mode must be one of: {', '.join(VALID_DOCUMENT_MODES)}"
            )
        document_style["documentFormat"] = {"documentMode": document_mode_upper}
        fields.append("documentFormat")

    return document_style, fields


def build_section_style(
    margin_top: Optional[float] = None,
    margin_bottom: Optional[float] = None,
    margin_left: Optional[float] = None,
    margin_right: Optional[float] = None,
    margin_header: Optional[float] = None,
    margin_footer: Optional[float] = None,
    page_number_start: Optional[int] = None,
    use_first_page_header_footer: Optional[bool] = None,
    flip_page_orientation: Optional[bool] = None,
    content_direction: Optional[str] = None,
    column_count: Optional[int] = None,
    column_spacing: Optional[float] = None,
    column_separator_style: Optional[str] = None,
) -> tuple[Dict[str, Any], list[str]]:
    """Build a sectionStyle object and explicit field mask."""
    section_style: Dict[str, Any] = {}
    fields: List[str] = []

    for value, field_name in (
        (margin_top, "marginTop"),
        (margin_bottom, "marginBottom"),
        (margin_left, "marginLeft"),
        (margin_right, "marginRight"),
        (margin_header, "marginHeader"),
        (margin_footer, "marginFooter"),
    ):
        if value is not None:
            section_style[field_name] = _build_dimension(value)
            fields.append(field_name)

    if page_number_start is not None:
        section_style["pageNumberStart"] = page_number_start
        fields.append("pageNumberStart")

    if use_first_page_header_footer is not None:
        section_style["useFirstPageHeaderFooter"] = use_first_page_header_footer
        fields.append("useFirstPageHeaderFooter")

    if flip_page_orientation is not None:
        section_style["flipPageOrientation"] = flip_page_orientation
        fields.append("flipPageOrientation")

    if content_direction is not None:
        content_direction_upper = content_direction.upper()
        if content_direction_upper not in VALID_CONTENT_DIRECTIONS:
            raise ValueError(
                "content_direction must be one of: "
                f"{', '.join(VALID_CONTENT_DIRECTIONS)}"
            )
        section_style["contentDirection"] = content_direction_upper
        fields.append("contentDirection")

    if column_separator_style is not None:
        column_separator_style_upper = column_separator_style.upper()
        if column_separator_style_upper not in VALID_COLUMN_SEPARATOR_STYLES:
            raise ValueError(
                "column_separator_style must be one of: "
                f"{', '.join(VALID_COLUMN_SEPARATOR_STYLES)}"
            )
        section_style["columnSeparatorStyle"] = column_separator_style_upper
        fields.append("columnSeparatorStyle")

    if column_count is not None or column_spacing is not None:
        if column_count is None:
            raise ValueError("column_count is required when specifying section columns")
        if column_count < 1 or column_count > 3:
            raise ValueError("column_count must be between 1 and 3")

        columns = []
        for _ in range(column_count):
            column: Dict[str, Any] = {}
            if column_spacing is not None:
                column["paddingEnd"] = _build_dimension(column_spacing)
            columns.append(column)
        section_style["columnProperties"] = columns
        fields.append("columnProperties")

    return section_style, fields


def build_table_cell_style(
    background_color: str = None,
    border_color: str = None,
    border_width: float = None,
    padding_top: float = None,
    padding_bottom: float = None,
    padding_left: float = None,
    padding_right: float = None,
    content_alignment: str = None,
    border_edges: Optional[List[str]] = None,
) -> tuple[Dict[str, Any], list[str]]:
    """
    Build a table cell style object for Google Docs API requests.

    Args:
        background_color: Cell background color as hex string "#RRGGBB"
        border_color: Cell border color as hex string "#RRGGBB"
        border_width: Cell border width in points
        padding_top: Top padding in points
        padding_bottom: Bottom padding in points
        padding_left: Left padding in points
        padding_right: Right padding in points
        content_alignment: Vertical content alignment ("TOP", "MIDDLE", "BOTTOM")
        border_edges: Border edges to update; omit for all four edges

    Returns:
        Tuple of (table_cell_style_dict, list_of_field_names)
    """
    table_cell_style = {}
    fields = []

    if border_edges is not None and not border_edges:
        raise ValueError("border_edges must contain at least one edge")

    if border_color is not None or border_width is not None or border_edges is not None:
        # TableCellBorder requires color, width and dashStyle. Default missing
        # members so color-only or width-only calls still form valid borders.
        border_style = {"dashStyle": "SOLID"}

        border_style["width"] = {
            "magnitude": border_width if border_width is not None else 1,
            "unit": "PT",
        }

        rgb = _normalize_color(
            border_color if border_color is not None else "#000000", "border_color"
        )
        border_style["color"] = {"color": {"rgbColor": rgb}}

        edge_map = TABLE_BORDER_EDGE_MAP
        if border_edges is not None:
            selected = []
            for edge in border_edges:
                edge_key = str(edge).strip().lower()
                if edge_key not in edge_map:
                    raise ValueError(
                        f"border_edges entries must be one of {sorted(edge_map)}, got '{edge}'"
                    )
                selected.append(edge_map[edge_key])
        else:
            selected = list(edge_map.values())

        for border_name in selected:
            table_cell_style[border_name] = border_style.copy()
            fields.append(border_name)

    if background_color is not None:
        rgb = _normalize_color(background_color, "background_color")
        table_cell_style["backgroundColor"] = {"color": {"rgbColor": rgb}}
        fields.append("backgroundColor")

    for padding_value, api_key in (
        (padding_top, "paddingTop"),
        (padding_bottom, "paddingBottom"),
        (padding_left, "paddingLeft"),
        (padding_right, "paddingRight"),
    ):
        if padding_value is not None:
            table_cell_style[api_key] = {"magnitude": padding_value, "unit": "PT"}
            fields.append(api_key)

    if content_alignment is not None:
        table_cell_style["contentAlignment"] = content_alignment.upper()
        fields.append("contentAlignment")

    return table_cell_style, fields


def create_insert_text_request(
    index: Optional[int],
    text: str,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
    end_of_segment: bool = False,
) -> Dict[str, Any]:
    """
    Create an insertText request for Google Docs API.

    Args:
        index: Position to insert text
        text: Text to insert
        tab_id: Optional ID of the tab to target

    Returns:
        Dictionary representing the insertText request
    """
    request = {"insertText": {"text": text}}
    request["insertText"].update(
        _build_location(
            index=index,
            tab_id=tab_id,
            segment_id=segment_id,
            end_of_segment=end_of_segment,
        )
    )
    return request


def create_insert_text_segment_request(
    index: int, text: str, segment_id: str, tab_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Create an insertText request for Google Docs API with segmentId (for headers/footers).

    Args:
        index: Position to insert text
        text: Text to insert
        segment_id: Segment ID (for targeting headers/footers)
        tab_id: Optional ID of the tab to target

    Returns:
        Dictionary representing the insertText request with segmentId and optional tabId
    """
    return create_insert_text_request(
        index=index,
        text=text,
        tab_id=tab_id,
        segment_id=segment_id,
    )


def create_delete_range_request(
    start_index: int,
    end_index: int,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create a deleteContentRange request for Google Docs API.

    Args:
        start_index: Start position of content to delete
        end_index: End position of content to delete
        tab_id: Optional ID of the tab to target

    Returns:
        Dictionary representing the deleteContentRange request
    """
    return {
        "deleteContentRange": {
            "range": _build_range(start_index, end_index, tab_id, segment_id)
        }
    }


def create_format_text_request(
    start_index: int,
    end_index: int,
    bold: bool = None,
    italic: bool = None,
    underline: bool = None,
    strikethrough: bool = None,
    font_size: float = None,
    font_family: str = None,
    font_weight: int = None,
    text_color: str = None,
    background_color: str = None,
    link_url: str = None,
    clear_link: bool = None,
    baseline_offset: str = None,
    small_caps: bool = None,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Create an updateTextStyle request for Google Docs API.

    Args:
        start_index: Start position of text to format
        end_index: End position of text to format
        bold: Whether text should be bold
        italic: Whether text should be italic
        underline: Whether text should be underlined
        strikethrough: Whether text should be struck through
        font_size: Font size in points
        font_family: Font family name
        text_color: Text color as hex string "#RRGGBB"
        background_color: Background (highlight) color as hex string "#RRGGBB"
        link_url: Hyperlink URL (http/https)
        tab_id: Optional ID of the tab to target

    Returns:
        Dictionary representing the updateTextStyle request, or None if no styles provided
    """
    text_style, fields = build_text_style(
        bold,
        italic,
        underline,
        strikethrough,
        font_size,
        font_family,
        font_weight,
        text_color,
        background_color,
        link_url,
        clear_link,
        baseline_offset,
        small_caps,
    )

    if not text_style:
        return None

    return {
        "updateTextStyle": {
            "range": _build_range(start_index, end_index, tab_id, segment_id),
            "textStyle": text_style,
            "fields": ",".join(fields),
        }
    }


def create_update_paragraph_style_request(
    start_index: int,
    end_index: int,
    heading_level: int = None,
    alignment: str = None,
    line_spacing: float = None,
    indent_first_line: float = None,
    indent_start: float = None,
    indent_end: float = None,
    space_above: float = None,
    space_below: float = None,
    tab_id: Optional[str] = None,
    named_style_type: Optional[str] = None,
    segment_id: Optional[str] = None,
    direction: Optional[str] = None,
    keep_lines_together: Optional[bool] = None,
    keep_with_next: Optional[bool] = None,
    avoid_widow_and_orphan: Optional[bool] = None,
    page_break_before: Optional[bool] = None,
    spacing_mode: Optional[str] = None,
    shading_color: Optional[str] = None,
    border_edges: Optional[List[str]] = None,
    border_color: Optional[str] = None,
    border_width: Optional[float] = None,
    border_padding: Optional[float] = None,
    border_dash: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Create an updateParagraphStyle request for Google Docs API.

    Args:
        start_index: Start position of paragraph range. For the main body,
            0 is accepted as an alias for the first writable position.
        end_index: End position of paragraph range
        heading_level: Heading level 0-6 (0 = NORMAL_TEXT, 1-6 = HEADING_N)
        alignment: Text alignment - 'START', 'CENTER', 'END', or 'JUSTIFIED'
        line_spacing: Line spacing multiplier (1.0 = single, 2.0 = double)
        indent_first_line: First line indent in points
        indent_start: Left/start indent in points
        indent_end: Right/end indent in points
        space_above: Space above paragraph in points
        space_below: Space below paragraph in points
        tab_id: Optional ID of the tab to target
        named_style_type: Direct named style (TITLE, SUBTITLE, HEADING_1..6, NORMAL_TEXT)

    Returns:
        Dictionary representing the updateParagraphStyle request, or None if no styles provided
    """
    paragraph_style, fields = build_paragraph_style(
        heading_level=heading_level,
        alignment=alignment,
        line_spacing=line_spacing,
        indent_first_line=indent_first_line,
        indent_start=indent_start,
        indent_end=indent_end,
        space_above=space_above,
        space_below=space_below,
        named_style_type=named_style_type,
        direction=direction,
        keep_lines_together=keep_lines_together,
        keep_with_next=keep_with_next,
        avoid_widow_and_orphan=avoid_widow_and_orphan,
        page_break_before=page_break_before,
        spacing_mode=spacing_mode,
        shading_color=shading_color,
        border_edges=border_edges,
        border_color=border_color,
        border_width=border_width,
        border_padding=border_padding,
        border_dash=border_dash,
    )

    if not paragraph_style:
        return None

    normalized_start_index = _normalize_body_start_index(
        start_index, tab_id, segment_id
    )

    return {
        "updateParagraphStyle": {
            "range": _build_range(
                normalized_start_index, end_index, tab_id, segment_id
            ),
            "paragraphStyle": paragraph_style,
            "fields": ",".join(fields),
        }
    }


def create_find_replace_request(
    find_text: str,
    replace_text: str,
    match_case: bool = False,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create a replaceAllText request for Google Docs API.

    Args:
        find_text: Text to find
        replace_text: Text to replace with
        match_case: Whether to match case exactly
        tab_id: Optional ID of the tab to target

    Returns:
        Dictionary representing the replaceAllText request
    """
    request = {
        "replaceAllText": {
            "containsText": {"text": find_text, "matchCase": match_case},
            "replaceText": replace_text,
        }
    }
    tabs_criteria = _build_tabs_criteria(tab_id)
    if tabs_criteria:
        request["replaceAllText"]["tabsCriteria"] = tabs_criteria
    return request


def create_insert_table_request(
    index: Optional[int],
    rows: int,
    columns: int,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
    end_of_segment: bool = False,
) -> Dict[str, Any]:
    """
    Create an insertTable request for Google Docs API.

    Args:
        index: Position to insert table
        rows: Number of rows
        columns: Number of columns
        tab_id: Optional ID of the tab to target

    Returns:
        Dictionary representing the insertTable request
    """
    request = {"insertTable": {"rows": rows, "columns": columns}}
    request["insertTable"].update(
        _build_location(
            index=index,
            tab_id=tab_id,
            segment_id=segment_id,
            end_of_segment=end_of_segment,
        )
    )
    return request


def create_update_table_cell_style_request(
    table_start_index: int,
    background_color: str = None,
    border_color: str = None,
    border_width: float = None,
    padding_top: float = None,
    padding_bottom: float = None,
    padding_left: float = None,
    padding_right: float = None,
    content_alignment: str = None,
    row_index: int = None,
    column_index: int = None,
    row_span: int = None,
    column_span: int = None,
    tab_id: Optional[str] = None,
    border_edges: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Create an updateTableCellStyle request for Google Docs API.

    Args:
        table_start_index: Start index of the target table
        background_color: Cell background color as hex string "#RRGGBB"
        border_color: Cell border color as hex string "#RRGGBB"
        border_width: Cell border width in points
        padding_top: Top padding in points
        padding_bottom: Bottom padding in points
        padding_left: Left padding in points
        padding_right: Right padding in points
        content_alignment: Vertical content alignment ("TOP", "MIDDLE", "BOTTOM")
        row_index: Optional starting row index for a sub-range
        column_index: Optional starting column index for a sub-range
        row_span: Optional row span for a sub-range (defaults to 1)
        column_span: Optional column span for a sub-range (defaults to 1)
        tab_id: Optional ID of the tab to target

    Returns:
        Dictionary representing the updateTableCellStyle request, or None if no
        style fields were provided
    """
    table_cell_style, fields = build_table_cell_style(
        background_color=background_color,
        border_color=border_color,
        border_width=border_width,
        padding_top=padding_top,
        padding_bottom=padding_bottom,
        padding_left=padding_left,
        padding_right=padding_right,
        content_alignment=content_alignment,
        border_edges=border_edges,
    )
    if not table_cell_style:
        return None

    location = {"index": table_start_index}
    if tab_id:
        location["tabId"] = tab_id

    request: Dict[str, Any] = {
        "tableCellStyle": table_cell_style,
        "fields": ",".join(fields),
    }

    uses_table_range = any(
        value is not None for value in (row_index, column_index, row_span, column_span)
    )
    if uses_table_range:
        if row_index is None or column_index is None:
            raise ValueError(
                "row_index and column_index are required when targeting a table cell range"
            )

        request["tableRange"] = {
            "tableCellLocation": {
                "tableStartLocation": location,
                "rowIndex": row_index,
                "columnIndex": column_index,
            },
            "rowSpan": 1 if row_span is None else row_span,
            "columnSpan": 1 if column_span is None else column_span,
        }
    else:
        request["tableStartLocation"] = location

    return {"updateTableCellStyle": request}


def create_insert_page_break_request(
    index: Optional[int],
    tab_id: Optional[str] = None,
    end_of_segment: bool = False,
) -> Dict[str, Any]:
    """
    Create an insertPageBreak request for Google Docs API.

    Args:
        index: Position to insert page break
        tab_id: Optional ID of the tab to target

    Returns:
        Dictionary representing the insertPageBreak request
    """
    request = {"insertPageBreak": {}}
    request["insertPageBreak"].update(
        _build_location(index=index, tab_id=tab_id, end_of_segment=end_of_segment)
    )
    return request


def create_insert_doc_tab_request(
    title: str, index: int, parent_tab_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Create an addDocumentTab request for Google Docs API.

    Args:
        title: Title of the new tab
        index: Position to insert the tab
        parent_tab_id: Optional ID of the parent tab to nest under

    Returns:
        Dictionary representing the addDocumentTab request
    """
    tab_properties: Dict[str, Any] = {
        "title": title,
        "index": index,
    }
    if parent_tab_id:
        tab_properties["parentTabId"] = parent_tab_id
    return {
        "addDocumentTab": {
            "tabProperties": tab_properties,
        }
    }


def create_delete_doc_tab_request(tab_id: str) -> Dict[str, Any]:
    """
    Create a deleteDocumentTab request for Google Docs API.

    Args:
        tab_id: ID of the tab to delete

    Returns:
        Dictionary representing the deleteDocumentTab request
    """
    return {"deleteTab": {"tabId": tab_id}}


def create_update_doc_tab_request(tab_id: str, title: str) -> Dict[str, Any]:
    """
    Create an updateDocumentTab request for Google Docs API.

    Args:
        tab_id: ID of the tab to update
        title: New title for the tab

    Returns:
        Dictionary representing the updateDocumentTab request
    """
    return {
        "updateDocumentTabProperties": {
            "tabProperties": {
                "tabId": tab_id,
                "title": title,
            },
            "fields": "title",
        }
    }


def create_insert_image_request(
    index: Optional[int],
    image_uri: str,
    width: int = None,
    height: int = None,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
    end_of_segment: bool = False,
) -> Dict[str, Any]:
    """
    Create an insertInlineImage request for Google Docs API.

    Args:
        index: Position to insert image
        image_uri: URI of the image (Drive URL or public URL)
        width: Image width in points
        height: Image height in points
        tab_id: Optional ID of the tab to target

    Returns:
        Dictionary representing the insertInlineImage request
    """
    request = {"insertInlineImage": {"uri": image_uri}}
    request["insertInlineImage"].update(
        _build_location(
            index=index,
            tab_id=tab_id,
            segment_id=segment_id,
            end_of_segment=end_of_segment,
        )
    )

    # Add size properties if specified
    object_size = {}
    if width is not None:
        object_size["width"] = {"magnitude": width, "unit": "PT"}
    if height is not None:
        object_size["height"] = {"magnitude": height, "unit": "PT"}

    if object_size:
        request["insertInlineImage"]["objectSize"] = object_size

    return request


def create_insert_person_request(
    index: Optional[int],
    email: str,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
    end_of_segment: bool = False,
) -> Dict[str, Any]:
    """Create an insertPerson request that adds a person smart chip for ``email``."""
    return {
        "insertPerson": {
            "personProperties": {"email": email},
            **_build_location(
                index=index,
                tab_id=tab_id,
                segment_id=segment_id,
                end_of_segment=end_of_segment,
            ),
        }
    }


def create_dropdown_definition_request(
    title: str,
    options: list[dict[str, Any]],
    dropdown_definition_id: Optional[str] = None,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a tab-scoped native dropdown definition without modifying document text."""
    choices = []
    for option in options:
        choice = {"displayValue": option["display_value"]}
        if option.get("option_id") is not None:
            choice["optionId"] = option["option_id"]
        style = {}
        for source, target in (
            ("text_color", "foregroundColor"),
            ("background_color", "backgroundColor"),
        ):
            if option.get(source) is not None:
                style[target] = _build_optional_color(option[source], source)
        if style:
            choice["textStyle"] = style
        choices.append(choice)
    definition = {"dropdownDefinitionProperties": {"title": title, "options": choices}}
    if dropdown_definition_id is not None:
        definition["dropdownDefinitionId"] = dropdown_definition_id
    request = {"dropdownDefinition": definition}
    if tab_id is not None:
        request["tabId"] = tab_id
    return {"createDropdownDefinition": request}


def create_insert_dropdown_request(
    index: Optional[int],
    dropdown_definition_id: str,
    selected_option_id: Optional[str] = None,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
    end_of_segment: bool = False,
) -> Dict[str, Any]:
    """Insert a native chip referencing a definition in the same tab."""
    request = {
        "dropdownDefinitionId": dropdown_definition_id,
        **_build_location(index, tab_id, segment_id, end_of_segment),
    }
    if selected_option_id is not None:
        request["selectedOptionId"] = selected_option_id
    return {"insertDropdown": request}


def create_insert_date_request(
    index: Optional[int],
    date: str,
    date_format: Optional[str] = None,
    time_format: Optional[str] = None,
    timezone: Optional[str] = None,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
    end_of_segment: bool = False,
) -> Dict[str, Any]:
    """Create an insertDate request; a date-only value is sent as noon in ``timezone`` or UTC."""
    moment = datetime.fromisoformat(date.replace("Z", "+00:00"))
    if "T" not in date:
        moment = moment.replace(
            hour=12, tzinfo=ZoneInfo(timezone) if timezone else dt_timezone.utc
        )
    props: Dict[str, Any] = {
        "timestamp": moment.astimezone(dt_timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "dateFormat": date_format or "DATE_FORMAT_MONTH_DAY_YEAR_ABBREVIATED",
    }
    if time_format:
        props["timeFormat"] = time_format
    if timezone:
        props["timeZoneId"] = timezone
    return {
        "insertDate": {
            "dateElementProperties": props,
            **_build_location(
                index=index,
                tab_id=tab_id,
                segment_id=segment_id,
                end_of_segment=end_of_segment,
            ),
        }
    }


def create_bullet_list_request(
    start_index: int,
    end_index: int,
    list_type: str = "UNORDERED",
    nesting_level: int = None,
    paragraph_start_indices: Optional[list[int]] = None,
    doc_tab_id: Optional[str] = None,
    bullet_preset: Optional[str] = None,
    segment_id: Optional[str] = None,
) -> list[Dict[str, Any]]:
    """
    Create requests to apply bullet list formatting with optional nesting.

    Google Docs infers list nesting from leading tab characters. To set a nested
    level, this helper inserts literal tab characters before each targeted
    paragraph, then calls createParagraphBullets. This is a Docs API workaround
    and does temporarily mutate content/index positions while the batch executes.

    Args:
        start_index: Start of text range to convert to list
        end_index: End of text range to convert to list
        list_type: Type of list ("UNORDERED" or "ORDERED")
        nesting_level: Nesting level (0-8, where 0 is top level). If None or 0, no tabs added.
        paragraph_start_indices: Optional paragraph start positions for ranges with
            multiple paragraphs. If omitted, only start_index is tab-prefixed.
        doc_tab_id: Optional ID of the tab to target

    Returns:
        List of request dictionaries (insertText for nesting tabs if needed,
        then createParagraphBullets)
    """
    start_index = _normalize_body_start_index(start_index, doc_tab_id, segment_id)

    if bullet_preset is None:
        if list_type == "UNORDERED":
            bullet_preset = "BULLET_DISC_CIRCLE_SQUARE"
        elif list_type == "CHECKBOX":
            bullet_preset = "BULLET_CHECKBOX"
        else:
            bullet_preset = "NUMBERED_DECIMAL_ALPHA_ROMAN"
    elif bullet_preset not in VALID_BULLET_PRESETS:
        raise ValueError(
            f"bullet_preset must be one of: {', '.join(VALID_BULLET_PRESETS)}"
        )

    # Validate nesting level
    if nesting_level is not None:
        if not isinstance(nesting_level, int):
            raise ValueError("nesting_level must be an integer between 0 and 8")
        if nesting_level < 0 or nesting_level > 8:
            raise ValueError("nesting_level must be between 0 and 8")

    requests = []

    # Insert tabs for nesting if needed (nesting_level > 0).
    # For multi-paragraph ranges, callers should provide paragraph_start_indices.
    if nesting_level and nesting_level > 0:
        tabs = "\t" * nesting_level
        paragraph_starts = paragraph_start_indices or [start_index]
        paragraph_starts = sorted(set(paragraph_starts))

        if any(not isinstance(idx, int) for idx in paragraph_starts):
            raise ValueError("paragraph_start_indices must contain only integers")

        original_start = start_index
        original_end = end_index
        inserted_char_count = 0

        for paragraph_start in paragraph_starts:
            adjusted_start = paragraph_start + inserted_char_count
            requests.append(
                create_insert_text_request(
                    adjusted_start,
                    tabs,
                    doc_tab_id,
                    segment_id=segment_id,
                )
            )
            inserted_char_count += nesting_level

        # Keep createParagraphBullets range aligned to the same logical content.
        start_index += (
            sum(1 for idx in paragraph_starts if idx < original_start) * nesting_level
        )
        end_index += (
            sum(1 for idx in paragraph_starts if idx < original_end) * nesting_level
        )

    # Create the bullet list
    range_obj = _build_range(start_index, end_index, doc_tab_id, segment_id)

    requests.append(
        {
            "createParagraphBullets": {
                "range": range_obj,
                "bulletPreset": bullet_preset,
            }
        }
    )

    return requests


def create_delete_bullet_list_request(
    start_index: int,
    end_index: int,
    doc_tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create a deleteParagraphBullets request to remove bullet/list formatting.

    Args:
        start_index: Start of the paragraph range
        end_index: End of the paragraph range
        doc_tab_id: Optional ID of the tab to target

    Returns:
        Dictionary representing the deleteParagraphBullets request
    """
    start_index = _normalize_body_start_index(start_index, doc_tab_id, segment_id)

    return {
        "deleteParagraphBullets": {
            "range": _build_range(start_index, end_index, doc_tab_id, segment_id),
        }
    }


def create_named_range_request(
    name: str,
    start_index: int,
    end_index: int,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a createNamedRange request."""
    return {
        "createNamedRange": {
            "name": name,
            "range": _build_range(start_index, end_index, tab_id, segment_id),
        }
    }


def create_delete_named_range_request(
    named_range_id: Optional[str] = None,
    named_range_name: Optional[str] = None,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a deleteNamedRange request."""
    request: Dict[str, Any] = {}
    if named_range_id is not None:
        request["namedRangeId"] = named_range_id
    if named_range_name is not None:
        request["name"] = named_range_name
    tabs_criteria = _build_tabs_criteria(tab_id)
    if tabs_criteria:
        request["tabsCriteria"] = tabs_criteria
    return {"deleteNamedRange": request}


def create_replace_named_range_content_request(
    text: str,
    named_range_id: Optional[str] = None,
    named_range_name: Optional[str] = None,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a replaceNamedRangeContent request."""
    request: Dict[str, Any] = {"text": text}
    if named_range_id is not None:
        request["namedRangeId"] = named_range_id
    if named_range_name is not None:
        request["namedRangeName"] = named_range_name
    tabs_criteria = _build_tabs_criteria(tab_id)
    if tabs_criteria:
        request["tabsCriteria"] = tabs_criteria
    return {"replaceNamedRangeContent": request}


def create_insert_section_break_request(
    index: Optional[int] = None,
    section_type: str = "NEXT_PAGE",
    end_of_segment: bool = False,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create an insertSectionBreak request."""
    section_type_upper = section_type.upper()
    if section_type_upper not in VALID_SECTION_TYPES:
        raise ValueError(
            f"section_type must be one of: {', '.join(VALID_SECTION_TYPES)}"
        )
    request = {"insertSectionBreak": {"sectionType": section_type_upper}}
    request["insertSectionBreak"].update(
        _build_location(index=index, tab_id=tab_id, end_of_segment=end_of_segment)
    )
    return request


def create_update_document_style_request(
    *,
    tab_id: Optional[str] = None,
    background_color: Optional[str] = None,
    margin_top: Optional[float] = None,
    margin_bottom: Optional[float] = None,
    margin_left: Optional[float] = None,
    margin_right: Optional[float] = None,
    margin_header: Optional[float] = None,
    margin_footer: Optional[float] = None,
    page_width: Optional[float] = None,
    page_height: Optional[float] = None,
    page_number_start: Optional[int] = None,
    use_even_page_header_footer: Optional[bool] = None,
    use_first_page_header_footer: Optional[bool] = None,
    flip_page_orientation: Optional[bool] = None,
    document_mode: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Create an updateDocumentStyle request."""
    document_style, fields = build_document_style(
        background_color=background_color,
        margin_top=margin_top,
        margin_bottom=margin_bottom,
        margin_left=margin_left,
        margin_right=margin_right,
        margin_header=margin_header,
        margin_footer=margin_footer,
        page_width=page_width,
        page_height=page_height,
        page_number_start=page_number_start,
        use_even_page_header_footer=use_even_page_header_footer,
        use_first_page_header_footer=use_first_page_header_footer,
        flip_page_orientation=flip_page_orientation,
        document_mode=document_mode,
    )
    if not document_style:
        return None

    request: Dict[str, Any] = {
        "updateDocumentStyle": {
            "documentStyle": document_style,
            "fields": ",".join(fields),
        }
    }
    if tab_id:
        request["updateDocumentStyle"]["tabId"] = tab_id
    return request


def create_update_section_style_request(
    start_index: int,
    end_index: int,
    *,
    tab_id: Optional[str] = None,
    margin_top: Optional[float] = None,
    margin_bottom: Optional[float] = None,
    margin_left: Optional[float] = None,
    margin_right: Optional[float] = None,
    margin_header: Optional[float] = None,
    margin_footer: Optional[float] = None,
    page_number_start: Optional[int] = None,
    use_first_page_header_footer: Optional[bool] = None,
    flip_page_orientation: Optional[bool] = None,
    content_direction: Optional[str] = None,
    column_count: Optional[int] = None,
    column_spacing: Optional[float] = None,
    column_separator_style: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Create an updateSectionStyle request."""
    section_style, fields = build_section_style(
        margin_top=margin_top,
        margin_bottom=margin_bottom,
        margin_left=margin_left,
        margin_right=margin_right,
        margin_header=margin_header,
        margin_footer=margin_footer,
        page_number_start=page_number_start,
        use_first_page_header_footer=use_first_page_header_footer,
        flip_page_orientation=flip_page_orientation,
        content_direction=content_direction,
        column_count=column_count,
        column_spacing=column_spacing,
        column_separator_style=column_separator_style,
    )
    if not section_style:
        return None

    return {
        "updateSectionStyle": {
            "range": _build_range(start_index, end_index, tab_id),
            "sectionStyle": section_style,
            "fields": ",".join(fields),
        }
    }


def create_create_header_footer_request(
    section_type: str,
    header_footer_type: str = "DEFAULT",
    section_break_index: Optional[int] = None,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a createHeader/createFooter request.

    Only sectionBreakLocation carries a tab ID, so a tab-wide header or footer
    points at the tab's first section break, which applies to its DocumentStyle.
    """
    header_footer_type_upper = header_footer_type.upper()
    if header_footer_type_upper == "FIRST_PAGE_ONLY":
        header_footer_type_upper = "DEFAULT"

    request: Dict[str, Any] = {"type": header_footer_type_upper}
    if tab_id and section_break_index is None:
        section_break_index = 0
    if section_break_index is not None:
        request["sectionBreakLocation"] = {"index": section_break_index}
        if tab_id:
            request["sectionBreakLocation"]["tabId"] = tab_id

    if section_type == "header":
        return {"createHeader": request}
    if section_type == "footer":
        return {"createFooter": request}
    raise ValueError("section_type must be 'header' or 'footer'")


def create_insert_table_row_request(
    table_start_index: int,
    row_index: int,
    insert_below: bool = True,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build an insertTableRow request."""
    location: Dict[str, Any] = {"index": table_start_index}
    if tab_id:
        location["tabId"] = tab_id
    return {
        "insertTableRow": {
            "tableCellLocation": {
                "tableStartLocation": location,
                "rowIndex": row_index,
                "columnIndex": 0,
            },
            "insertBelow": insert_below,
        }
    }


def create_delete_table_row_request(
    table_start_index: int,
    row_index: int,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a deleteTableRow request."""
    location: Dict[str, Any] = {"index": table_start_index}
    if tab_id:
        location["tabId"] = tab_id
    return {
        "deleteTableRow": {
            "tableCellLocation": {
                "tableStartLocation": location,
                "rowIndex": row_index,
                "columnIndex": 0,
            }
        }
    }


def create_insert_table_column_request(
    table_start_index: int,
    column_index: int,
    insert_right: bool = True,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build an insertTableColumn request."""
    location: Dict[str, Any] = {"index": table_start_index}
    if tab_id:
        location["tabId"] = tab_id
    return {
        "insertTableColumn": {
            "tableCellLocation": {
                "tableStartLocation": location,
                "rowIndex": 0,
                "columnIndex": column_index,
            },
            "insertRight": insert_right,
        }
    }


def create_delete_table_column_request(
    table_start_index: int,
    column_index: int,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a deleteTableColumn request."""
    location: Dict[str, Any] = {"index": table_start_index}
    if tab_id:
        location["tabId"] = tab_id
    return {
        "deleteTableColumn": {
            "tableCellLocation": {
                "tableStartLocation": location,
                "rowIndex": 0,
                "columnIndex": column_index,
            }
        }
    }


def _build_table_range(
    table_start_index: int,
    row_index: int,
    column_index: int,
    row_span: int,
    column_span: int,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a tableRange object used by merge/unmerge requests."""
    location: Dict[str, Any] = {"index": table_start_index}
    if tab_id:
        location["tabId"] = tab_id
    return {
        "tableRange": {
            "tableCellLocation": {
                "tableStartLocation": location,
                "rowIndex": row_index,
                "columnIndex": column_index,
            },
            "rowSpan": row_span,
            "columnSpan": column_span,
        }
    }


def create_merge_table_cells_request(
    table_start_index: int,
    row_index: int,
    column_index: int,
    row_span: int,
    column_span: int,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a mergeTableCells request."""
    return {
        "mergeTableCells": _build_table_range(
            table_start_index, row_index, column_index, row_span, column_span, tab_id
        )
    }


def create_unmerge_table_cells_request(
    table_start_index: int,
    row_index: int,
    column_index: int,
    row_span: int,
    column_span: int,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build an unmergeTableCells request."""
    return {
        "unmergeTableCells": _build_table_range(
            table_start_index, row_index, column_index, row_span, column_span, tab_id
        )
    }


def create_update_table_column_properties_request(
    table_start_index: int,
    column_indices: list,
    width: float = None,
    width_type: str = None,
    tab_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Build an updateTableColumnProperties request. Returns None if no properties set."""
    location: Dict[str, Any] = {"index": table_start_index}
    if tab_id:
        location["tabId"] = tab_id

    properties: Dict[str, Any] = {}
    fields = []

    if width is not None:
        properties["width"] = {"magnitude": width, "unit": "PT"}
        fields.append("width")

    if width_type is not None:
        properties["widthType"] = width_type
        fields.append("widthType")

    if not fields:
        return None

    return {
        "updateTableColumnProperties": {
            "tableStartLocation": location,
            "columnIndices": column_indices,
            "tableColumnProperties": properties,
            "fields": ",".join(fields),
        }
    }


def create_update_table_row_style_request(
    table_start_index: int,
    row_indices: list,
    min_row_height: float = None,
    tab_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Build an updateTableRowStyle request. Returns None if no properties set.

    Args:
        table_start_index: Index of the table's start location.
        row_indices: Zero-based row indices to style (e.g. [0] for the header row).
        min_row_height: Minimum row height in points.
        tab_id: Optional tab ID.

    Note: ``tableHeader`` is exposed on TableRowStyle when reading a document,
    but it cannot be updated through updateTableRowStyle. The Docs API rejects
    that field on this request with a 400 error ("Unallowed field: tableHeader").
    Use create_pin_table_header_rows_request instead.

    Reference:
        https://developers.google.com/workspace/docs/api/reference/rest/v1/documents/request#UpdateTableRowStyleRequest
        https://developers.google.com/workspace/docs/api/reference/rest/v1/documents#TableRowStyle
    """
    location: Dict[str, Any] = {"index": table_start_index}
    if tab_id:
        location["tabId"] = tab_id

    row_style: Dict[str, Any] = {}
    fields = []

    if min_row_height is not None:
        row_style["minRowHeight"] = _build_dimension(min_row_height)
        fields.append("minRowHeight")

    if not fields:
        return None

    return {
        "updateTableRowStyle": {
            "tableStartLocation": location,
            "rowIndices": row_indices,
            "tableRowStyle": row_style,
            "fields": ",".join(fields),
        }
    }


def create_pin_table_header_rows_request(
    table_start_index: int,
    pinned_header_rows_count: int,
    tab_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a pinTableHeaderRows request to repeat the leading table rows on each page.

    This is a dedicated Docs API request distinct from updateTableRowStyle. Although
    TableRowStyle reports whether a row is a header, the writable request sets the
    number of leading rows to pin for the table as a whole (0 unpins all rows).

    Args:
        table_start_index: Index of the table's start location.
        pinned_header_rows_count: Number of leading rows to pin as a repeating header.
        tab_id: Optional tab ID.

    Reference:
        https://developers.google.com/workspace/docs/api/reference/rest/v1/documents/request#PinTableHeaderRowsRequest
    """
    if pinned_header_rows_count < 0:
        raise ValueError("pinned_header_rows_count must be non-negative")

    location: Dict[str, Any] = {"index": table_start_index}
    if tab_id:
        location["tabId"] = tab_id

    return {
        "pinTableHeaderRows": {
            "tableStartLocation": location,
            "pinnedHeaderRowsCount": pinned_header_rows_count,
        }
    }


def validate_operation(operation: Dict[str, Any]) -> tuple[bool, str]:
    """
    Validate a batch operation dictionary.

    Args:
        operation: Operation dictionary to validate

    Returns:
        Tuple of (is_valid, error_message)
    """
    op_type = operation.get("type")
    if not op_type:
        return False, "Missing 'type' field"

    # Validate required fields for each operation type
    required_fields = {
        "insert_text": ["text"],
        "delete_text": ["start_index", "end_index"],
        "replace_text": ["start_index", "end_index", "text"],
        "format_text": ["start_index", "end_index"],
        "update_paragraph_style": ["start_index", "end_index"],
        "update_table_cell_style": ["table_start_index"],
        "insert_table": ["rows", "columns"],
        "insert_page_break": [],
        "insert_section_break": [],
        "find_replace": ["find_text", "replace_text"],
        "create_bullet_list": ["start_index", "end_index"],
        "create_named_range": ["name", "start_index", "end_index"],
        "replace_named_range_content": ["text"],
        "delete_named_range": [],
        "update_document_style": [],
        "update_section_style": ["start_index", "end_index"],
        "create_header_footer": ["section_type"],
        "insert_image": ["image_uri"],
        "insert_person": ["email"],
        "create_dropdown_definition": ["title", "options"],
        "insert_dropdown": ["dropdown_definition_id"],
        "insert_date": ["date"],
        "insert_doc_tab": ["title", "index"],
        "delete_doc_tab": ["tab_id"],
        "update_doc_tab": ["tab_id", "title"],
        "insert_table_row": ["table_start_index", "row_index"],
        "delete_table_row": ["table_start_index", "row_index"],
        "insert_table_column": ["table_start_index", "column_index"],
        "delete_table_column": ["table_start_index", "column_index"],
        "merge_table_cells": [
            "table_start_index",
            "row_index",
            "column_index",
            "row_span",
            "column_span",
        ],
        "unmerge_table_cells": [
            "table_start_index",
            "row_index",
            "column_index",
            "row_span",
            "column_span",
        ],
        "update_table_column_properties": ["table_start_index", "column_indices"],
        "update_table_row_style": ["table_start_index", "row_indices"],
        "pin_table_header_rows": ["table_start_index", "pinned_header_rows_count"],
    }

    if op_type not in required_fields:
        return False, f"Unsupported operation type: {op_type or 'None'}"

    for field in required_fields[op_type]:
        if field not in operation:
            return False, f"Missing required field: {field}"

    if op_type in {
        "insert_text",
        "insert_table",
        "insert_page_break",
        "insert_section_break",
        "insert_image",
        "insert_person",
        "insert_date",
        "insert_dropdown",
    }:
        provided = sum(
            [operation.get("index") is not None, bool(operation.get("end_of_segment"))]
            + [
                operation.get(field) is not None
                for field in ("after_heading", "before_heading", "anchor_text")
            ]
        )
        if provided != 1:
            return (
                False,
                "Provide exactly one of 'index', 'end_of_segment=true', "
                "'after_heading', 'before_heading' or 'anchor_text'.",
            )

    return True, ""


# Unicode OBJECT REPLACEMENT CHARACTER. Stands in for a paragraph element that
# occupies a document index but carries no text (inline object, page break,
# horizontal rule, footnote reference, ...), so extracted text keeps the same
# length as the document range it came from.
OBJECT_PLACEHOLDER = "\ufffc"

TAB_HEADER_FORMAT = "\n--- TAB: {tab_name} (ID: {tab_id}) ---\n"


def utf16_length(text: str) -> int:
    """Number of Google Docs index units in Unicode text (two for non-BMP characters)."""
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def _paragraph_element_text(element: Dict[str, Any]) -> str:
    """Text a single paragraph element contributes to index-aligned output.

    A textRun contributes its content verbatim; convert Python search offsets
    with utf16_length(text[:offset]) before constructing a Docs range. Every
    other element type is matched by its own index span rather than by name: the Docs API can add
    element types, and a type this code has not heard of still occupies indices,
    so deriving the width from startIndex/endIndex keeps alignment correct
    without a list to maintain.
    """
    text_run = element.get("textRun", {})
    if text_run and "content" in text_run:
        return text_run["content"]

    span = element.get("endIndex", 0) - element.get("startIndex", 0)
    return OBJECT_PLACEHOLDER * max(span, 0)


def extract_text_from_elements(
    elements: List[Dict[str, Any]],
    tab_name: Optional[str] = None,
    tab_id: Optional[str] = None,
    depth: int = 0,
) -> str:
    """Extract text from Google Docs structural elements, keeping indices aligned.

    Empty paragraphs are preserved: a paragraph whose only content is a newline
    still occupies an index, so dropping it shifts every subsequent offset and
    silently corrupts any index computed by searching the result.

    Search offsets are Python code points: use utf16_length(text[:offset])
    to convert them to Docs UTF-16 units before adding the range start index.
    A tab header, when requested, must be excluded from that conversion.

    Table cell text is included but is not index-aligned; the table, row and cell
    structure itself occupies indices that are not represented here.
    """
    if depth > 5:
        return ""

    text_lines = []
    if tab_name:
        text_lines.append(TAB_HEADER_FORMAT.format(tab_name=tab_name, tab_id=tab_id))

    for element in elements:
        if "paragraph" in element:
            para_elements = element.get("paragraph", {}).get("elements", [])
            text_lines.append(
                "".join(_paragraph_element_text(pe) for pe in para_elements)
            )
        elif "table" in element:
            for row in element.get("table", {}).get("tableRows", []):
                for cell in row.get("tableCells", []):
                    text_lines.append(
                        extract_text_from_elements(
                            cell.get("content", []), depth=depth + 1
                        )
                    )

    return "".join(text_lines)


def process_tab_hierarchy(tab: Dict[str, Any], level: int = 0) -> str:
    """Extract text from a tab and its nested child tabs, depth-first."""
    tab_text = ""

    if "documentTab" in tab:
        props = tab.get("tabProperties", {})
        tab_title = props.get("title", "Untitled Tab")
        tab_id = props.get("tabId", "Unknown ID")
        if level > 0:
            tab_title = "    " * level + f"{tab_title}"
        tab_body = tab.get("documentTab", {}).get("body", {}).get("content", [])
        tab_text += extract_text_from_elements(tab_body, tab_title, tab_id)

    for child_tab in tab.get("childTabs", []):
        tab_text += process_tab_hierarchy(child_tab, level + 1)

    return tab_text


# Narrow readback mask for standalone write receipts. Each paragraph entry
# names only the fields snapshot_paragraph_range reads: index span, named style,
# bullet presence, and text-run content. No document styles, named styles,
# lists, tables, or per-run text styles are requested.
_RECEIPT_PARAGRAPH_FIELDS = (
    "paragraph(paragraphStyle(namedStyleType),bullet,elements(textRun(content)))"
)
_RECEIPT_CONTENT_FIELDS = f"content(startIndex,endIndex,{_RECEIPT_PARAGRAPH_FIELDS})"
_RECEIPT_LEGACY_BODY_FIELDS = f"revisionId,body({_RECEIPT_CONTENT_FIELDS})"
_RECEIPT_LEGACY_SEGMENT_FIELDS = "revisionId,headers,footers,footnotes"
_RECEIPT_TAB_CHILD_LEVELS = 3
_RECEIPT_MAX_PARAGRAPHS = 20
_RECEIPT_PREVIEW_CHARS = 80


def _receipt_tab_tree_fields(document_fields: str) -> str:
    """Build a bounded tabs mask with three nested childTabs levels.

    Google Docs supports up to three nested tab levels. Targets deeper than the
    mask are treated as unavailable readbacks rather than failing the write.
    """
    node = f"tabProperties(tabId),documentTab({document_fields})"
    for _ in range(_RECEIPT_TAB_CHILD_LEVELS):
        node = f"tabProperties(tabId),documentTab({document_fields}),childTabs({node})"
    return f"tabs({node})"


def receipt_get_kwargs(
    document_id: str,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Return narrow documents.get kwargs for a post-write receipt.

    Legacy top-level body/header/footer fields are safe only without tabs
    fields in the same mask (issue #1108). Default and first-tab segment reads
    therefore stay on the legacy first-tab view; explicit tab or segment
    targets use includeTabsContent=True with a narrow tabs tree.
    """
    if not tab_id and not segment_id:
        return {"documentId": document_id, "fields": _RECEIPT_LEGACY_BODY_FIELDS}
    if not tab_id:
        return {"documentId": document_id, "fields": _RECEIPT_LEGACY_SEGMENT_FIELDS}

    document_fields = (
        "headers,footers,footnotes"
        if segment_id
        else f"body({_RECEIPT_CONTENT_FIELDS})"
    )
    return {
        "documentId": document_id,
        "includeTabsContent": True,
        "fields": f"revisionId,{_receipt_tab_tree_fields(document_fields)}",
    }


def _first_document_tab(tabs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """First documentTab anywhere in the tab tree."""
    for tab in tabs:
        if "documentTab" in tab:
            return tab["documentTab"]
        found = _first_document_tab(tab.get("childTabs", []))
        if found:
            return found
    return None


def _find_document_tab(
    tabs: List[Dict[str, Any]], target_tab_id: str
) -> Optional[Dict[str, Any]]:
    """documentTab for a given tab ID, anywhere in the tab tree."""
    for tab in tabs:
        if tab.get("tabProperties", {}).get("tabId") == target_tab_id:
            return tab.get("documentTab")
        found = _find_document_tab(tab.get("childTabs", []), target_tab_id)
        if found:
            return found
    return None


def target_document_tab(
    doc: Dict[str, Any], tab_id: Optional[str]
) -> Optional[Dict[str, Any]]:
    """documentTab for tab_id, else the first tab, else a doc without tabs."""
    tabs = doc.get("tabs", [])
    if tab_id:
        return _find_document_tab(tabs, tab_id)
    return _first_document_tab(tabs) if tabs else doc


def select_document_segment(
    doc: Dict[str, Any],
    tab_id: Optional[str],
    segment_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Select one tab and its body, header, footer or footnote coordinate space."""
    tab = target_document_tab(doc, tab_id)
    if tab is None:
        return None
    if not segment_id:
        return tab.get("body", {})
    for kind in ("headers", "footers", "footnotes"):
        if segment_id in tab.get(kind, {}):
            return tab[kind][segment_id]
    return None


def snapshot_paragraph_range(
    body_content: List[Dict[str, Any]], start: int, end: int
) -> List[Dict[str, Any]]:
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
                "text_preview": text[:_RECEIPT_PREVIEW_CHARS],
            }
        )
        if len(snapshot) >= _RECEIPT_MAX_PARAGRAPHS:
            break
    return snapshot


def request_receipt_range(
    requests: List[Dict[str, Any]],
    start_index: int,
    end_index: int,
    removed_leading_tabs: int = 0,
) -> tuple[int, int]:
    """Return the post-write paragraph range without widening it.

    createParagraphBullets removes pre-existing leading tabs as well as any tabs
    inserted for nesting, so request ranges can end after the final edited
    paragraph. Callers that know how many pre-existing leading tabs were removed
    can pass that count; otherwise the caller range remains best-effort without
    adding an extra document read.
    """
    if removed_leading_tabs < 0:
        removed_leading_tabs = 0
    return start_index, max(start_index, end_index - removed_leading_tabs)


def _service_http_credentials(
    service: Any,
) -> Optional[google.auth.credentials.Credentials]:
    """Return credentials owned by the service HTTP object, when present."""
    http = getattr(service, "_http", None)
    credentials = getattr(http, "credentials", None)
    if isinstance(credentials, google.auth.credentials.Credentials):
        return credentials
    return None


def _execute_document_get(
    service: Any,
    get_kwargs: Dict[str, Any],
    timeout: float,
) -> Any:
    """Execute one documents.get on a transport owned by this worker only."""
    request = service.documents().get(**get_kwargs)
    credentials = _service_http_credentials(service)
    if credentials is None:
        return request.execute()
    with closing(
        google_auth_httplib2.AuthorizedHttp(
            credentials,
            http=httplib2.Http(timeout=timeout),
        )
    ) as transport:
        request.http = transport
        return request.execute()


async def _run_bounded_document_get(
    service: Any,
    get_kwargs: Dict[str, Any],
    timeout: float,
) -> Any:
    """Run one bounded read; a timed-out worker closes its own transport."""
    return await asyncio.wait_for(
        asyncio.to_thread(_execute_document_get, service, get_kwargs, timeout),
        timeout=timeout,
    )


async def get_document_revision(service: Any, document_id: str) -> Optional[str]:
    """Read the pre-write revision with a timeout; never fail the write."""
    try:
        timeout = get_google_api_timeout()
        doc = await _run_bounded_document_get(
            service,
            {"documentId": document_id, "fields": "revisionId"},
            timeout,
        )
        if not isinstance(doc, dict):
            raise TypeError("unexpected documents.get response")
        return doc.get("revisionId")
    except Exception as exc:
        logger.warning(
            "Pre-write revision read failed for document %s (%s)",
            document_id,
            type(exc).__name__,
        )
        return None


async def read_paragraph_write_receipt(
    service: Any,
    document_id: str,
    start: int,
    end: int,
    revision_before: Optional[str] = None,
    tab_id: Optional[str] = None,
    segment_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Read a narrow post-write snapshot; never fail a successful write."""
    metadata: Dict[str, Any] = {
        "revision_before": revision_before,
        "revision_after": None,
        "tab_id": tab_id,
        "segment_id": segment_id,
        "document_length": None,
        "affected_range": [],
        "readback_available": False,
    }
    try:
        timeout = get_google_api_timeout()
        get_kwargs = receipt_get_kwargs(document_id, tab_id, segment_id)
        doc = await _run_bounded_document_get(service, get_kwargs, timeout)
        if not isinstance(doc, dict):
            raise TypeError("unexpected documents.get response")
        metadata["revision_after"] = doc.get("revisionId")
        segment = select_document_segment(doc, tab_id, segment_id)
        if segment is None or "content" not in segment:
            logger.warning(
                "Post-write receipt target not found for document %s "
                "(tab=%s, segment=%s)",
                document_id,
                tab_id,
                segment_id,
            )
            return metadata
        content = segment.get("content", [])
        metadata["document_length"] = content[-1].get("endIndex", 0) if content else 1
        metadata["affected_range"] = snapshot_paragraph_range(content, start, end)
        metadata["readback_available"] = True
    except Exception as exc:
        logger.warning(
            "Post-write receipt read failed for document %s (%s)",
            document_id,
            type(exc).__name__,
        )
    return metadata


def format_paragraph_style_receipt(
    base_message: str, link: str, metadata: Dict[str, Any]
) -> str:
    """Append revision, target, and affected-range details to a write confirmation."""
    parts = [base_message]
    revision_before = metadata.get("revision_before")
    revision_after = metadata.get("revision_after")
    if revision_before or revision_after:
        parts.append(
            f" Revision: {revision_before or 'unknown'} -> "
            f"{revision_after or 'unknown'}."
        )
    if not metadata.get("readback_available", False):
        parts.append(
            " Verification snapshot unavailable (post-write readback failed or "
            "timed out); the write succeeded."
        )
        parts.append(f" Link: {link}")
        return "".join(parts)

    tab_id = metadata.get("tab_id")
    segment_id = metadata.get("segment_id")
    if tab_id or segment_id:
        parts.append(
            f"\nTarget tab: {tab_id or 'first'}, segment: {segment_id or 'body'}."
        )
    document_length = metadata.get("document_length")
    if document_length is not None:
        parts.append(f" Document length: {document_length}.")
    affected = metadata.get("affected_range") or []
    if affected:
        parts.append("\nAffected range after edit:")
        for entry in affected:
            bullet = ", in list" if entry["in_list"] else ""
            preview = entry["text_preview"].replace("\n", " ").strip()
            parts.append(
                f"\n  [{entry['start_index']}-{entry['end_index']}] "
                f'{entry["named_style"] or "UNKNOWN"}{bullet}: "{preview}"'
            )
        parts.append("\n")
    else:
        parts.append(
            "\nNo top-level paragraph snapshot available for this range "
            "(table cells are not inspected)."
        )
    parts.append(f" Link: {link}")
    return "".join(parts)
