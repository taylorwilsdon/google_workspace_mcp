"""
Google Sheets Helper Functions

Shared utilities for Google Sheets operations including A1 parsing and
conditional formatting helpers.
"""

import asyncio
import csv
import io
import json
import logging
import math
import re
from pathlib import Path
from typing import Any, List, Optional, Union

from core.utils import NotARegularFileError, UserInputError, open_validated_file

logger = logging.getLogger(__name__)

MAX_GRID_METADATA_CELLS = 5000

# Cap rows fetched by read_sheet_values before calling values().get.
# Matches the tool default range (A1:Z1000). Open-ended or oversized A1
# ranges otherwise materialize the full sheet into memory.
MAX_READ_SHEET_ROWS = 1000

A1_PART_REGEX = re.compile(r"^([A-Za-z]*)(\d*)$")
SHEET_TITLE_SAFE_RE = re.compile(r"^[A-Za-z0-9_]+$")
COLUMN_LETTER_REGEX = re.compile(r"^[A-Za-z]+$")
QUOTED_SHEET_ONLY_REGEX = re.compile(r"^'(?:[^']|'')+'$")
QUOTED_SHEET_PREFIX_REGEX = re.compile(r"'((?:[^']|'')*)'!")
MERGE_TYPES = ("MERGE_ALL", "MERGE_COLUMNS", "MERGE_ROWS")
PASTE_TYPES = (
    "PASTE_NORMAL",
    "PASTE_VALUES",
    "PASTE_FORMAT",
    "PASTE_NO_BORDERS",
    "PASTE_FORMULA",
    "PASTE_DATA_VALIDATION",
    "PASTE_CONDITIONAL_FORMATTING",
)


def _column_to_index(column: str) -> Optional[int]:
    """Convert column letters (A, B, AA) to zero-based index."""
    if not column or not COLUMN_LETTER_REGEX.fullmatch(column):
        return None
    result = 0
    for char in column.upper():
        result = result * 26 + (ord(char) - ord("A") + 1)
    return result - 1


def _parse_a1_part(
    part: str, pattern: re.Pattern[str] = A1_PART_REGEX
) -> tuple[Optional[int], Optional[int]]:
    """
    Parse a single A1 part like 'B2' or 'C' into zero-based column/row indexes.
    Supports anchors like '$A$1' by stripping the dollar signs.
    """
    clean_part = part.replace("$", "")
    match = pattern.fullmatch(clean_part)
    if not match:
        raise UserInputError(f"Invalid A1 range part: '{part}'.")
    col_letters, row_digits = match.groups()
    col_idx = _column_to_index(col_letters) if col_letters else None
    row_idx = int(row_digits) - 1 if row_digits else None
    return col_idx, row_idx


def _split_sheet_and_range(range_name: str) -> tuple[Optional[str], str]:
    """
    Split an A1 notation into (sheet_name, range_part), handling quoted sheet names.

    Examples:
    - "Sheet1!A1:B2" -> ("Sheet1", "A1:B2")
    - "'My Sheet'!$A$1:$B$10" -> ("My Sheet", "$A$1:$B$10")
    - "A1:B2" -> (None, "A1:B2")
    """
    if "!" not in range_name:
        return None, range_name

    if range_name.startswith("'"):
        match = QUOTED_SHEET_PREFIX_REGEX.match(range_name)
        closing = match.end(1) if match else range_name.find("'!")
        if closing != -1:
            sheet_name = range_name[1:closing].replace("''", "'")
            a1_range = range_name[closing + 2 :]
            return sheet_name, a1_range

    sheet_name, a1_range = range_name.split("!", 1)
    return sheet_name.strip().strip("'"), a1_range


def _format_a1_part(col_idx: Optional[int], row_idx: Optional[int]) -> str:
    """Build an A1 cell/partial reference from zero-based indexes."""
    col = _index_to_column(col_idx) if col_idx is not None else ""
    row = str(row_idx + 1) if row_idx is not None else ""
    if not col and not row:
        raise UserInputError("A1 range part must include a column and/or row.")
    return f"{col}{row}"


def _format_read_clamp_note(range_name: str, clamped_range: str, max_rows: int) -> str:
    """Describe a rewritten read range and how to continue paging."""
    return (
        f"\n\nNote: Requested range '{range_name}' was clamped to '{clamped_range}' "
        f"(max {max_rows} rows per read). Request a later row window to continue."
    )


def _clamp_a1_read_rows(
    range_name: str, max_rows: int = MAX_READ_SHEET_ROWS
) -> tuple[str, Optional[str]]:
    """
    Rewrite an A1 range so it spans at most ``max_rows`` rows.

    Open-ended ranges (e.g. ``A:Z``, ``Sheet1!A1:Z``) and quoted whole-sheet
    references (e.g. ``'My Sheet'``) are closed to a finite end row. Oversized
    finite ranges are truncated from the start row. Bare identifiers are
    returned unchanged because they can refer to named ranges.

    Returns:
        (range_for_api, note): ``note`` is set when the range was rewritten.
    """
    if max_rows < 1:
        raise ValueError(f"max_rows must be >= 1, got {max_rows}")

    # A quoted sheet title without coordinates unambiguously addresses the
    # entire sheet. Bare identifiers are intentionally not handled here:
    # Google Sheets resolves them as named ranges when a matching name exists.
    if QUOTED_SHEET_ONLY_REGEX.fullmatch(range_name):
        clamped_range = f"{range_name}!1:{max_rows}"
        return clamped_range, _format_read_clamp_note(
            range_name, clamped_range, max_rows
        )

    sheet_name, a1_range = _split_sheet_and_range(range_name)
    if not a1_range:
        return range_name, None

    try:
        if ":" in a1_range:
            start, end = a1_range.split(":", 1)
        else:
            # Bare identifiers without a row (e.g. named ranges) are not A1
            # coordinates we can safely rewrite.
            start = end = a1_range
        start_col, start_row = _parse_a1_part(start)
        end_col, end_row = _parse_a1_part(end)
    except UserInputError:
        logger.warning(
            "Cannot clamp non-A1 sheet range %r; fetching as requested",
            range_name,
        )
        return range_name, None

    if ":" not in a1_range and start_row is None:
        return range_name, None

    effective_start = start_row if start_row is not None else 0
    max_end_row = effective_start + max_rows - 1

    clamped = False
    if start_row is None:
        start_row = effective_start
        clamped = True
    if end_row is None or end_row > max_end_row:
        end_row = max_end_row
        clamped = True

    if not clamped:
        return range_name, None

    range_ref = (
        _format_a1_part(start_col, start_row)
        if start_col == end_col and start_row == end_row
        else f"{_format_a1_part(start_col, start_row)}:{_format_a1_part(end_col, end_row)}"
    )
    if sheet_name is not None:
        clamped_range = f"{_quote_sheet_title_for_a1(sheet_name)}!{range_ref}"
    else:
        clamped_range = range_ref

    note = _format_read_clamp_note(range_name, clamped_range, max_rows)
    return clamped_range, note


def _parse_a1_range(range_name: str, sheets: List[dict]) -> dict:
    """
    Convert an A1-style range (with optional sheet name) into a GridRange.

    Falls back to the first sheet if none is provided.
    """
    sheet_name, a1_range = _split_sheet_and_range(range_name)

    if not sheets:
        raise UserInputError("Spreadsheet has no sheets.")

    target_sheet = None
    if sheet_name:
        for sheet in sheets:
            if sheet.get("properties", {}).get("title") == sheet_name:
                target_sheet = sheet
                break
        if target_sheet is None:
            available_titles = [
                sheet.get("properties", {}).get("title", "Untitled") for sheet in sheets
            ]
            available_list = ", ".join(available_titles) if available_titles else "none"
            raise UserInputError(
                f"Sheet '{sheet_name}' not found in spreadsheet. Available sheets: {available_list}."
            )
    else:
        target_sheet = sheets[0]

    props = target_sheet.get("properties", {})
    sheet_id = props.get("sheetId")

    if not a1_range:
        raise UserInputError("A1-style range must not be empty (e.g., 'A1', 'A1:B10').")

    if ":" in a1_range:
        start, end = a1_range.split(":", 1)
    else:
        start = end = a1_range

    start_col, start_row = _parse_a1_part(start)
    end_col, end_row = _parse_a1_part(end)

    if start_row is not None and end_row is not None and start_row > end_row:
        start_row, end_row = end_row, start_row
    if start_col is not None and end_col is not None and start_col > end_col:
        start_col, end_col = end_col, start_col

    grid_range = {"sheetId": sheet_id}
    if start_row is not None:
        grid_range["startRowIndex"] = start_row
    if start_col is not None:
        grid_range["startColumnIndex"] = start_col
    if end_row is not None:
        grid_range["endRowIndex"] = end_row + 1
    if end_col is not None:
        grid_range["endColumnIndex"] = end_col + 1

    return grid_range


def _parse_hex_color(color: Optional[str]) -> Optional[dict]:
    """
    Convert a hex color like '#RRGGBB' to Sheets API color (0-1 floats).
    """
    if not color:
        return None

    trimmed = color.strip()
    if trimmed.startswith("#"):
        trimmed = trimmed[1:]

    if len(trimmed) != 6:
        raise UserInputError(f"Color '{color}' must be in format #RRGGBB or RRGGBB.")

    try:
        red = int(trimmed[0:2], 16) / 255
        green = int(trimmed[2:4], 16) / 255
        blue = int(trimmed[4:6], 16) / 255
    except ValueError as exc:
        raise UserInputError(f"Color '{color}' is not valid hex.") from exc

    return {"red": red, "green": green, "blue": blue}


def _build_tab_style_properties(
    tab_color: Optional[str] = None,
    show_gridlines: Optional[bool] = None,
) -> tuple[dict, str, str]:
    """
    Build the sheet properties for manage_sheet_tab's "style" action.

    Args:
        tab_color: Hex color for the tab, or "none" to remove it.
        show_gridlines: Whether the sheet shows gridlines.

    Returns:
        The properties to set (without sheetId), the fields mask, and a
        short human-readable summary.
    """
    if tab_color is None and show_gridlines is None:
        raise UserInputError("action='style' needs tab_color and/or show_gridlines.")

    properties: dict = {}
    fields = []
    parts = []
    if tab_color is not None:
        color = tab_color.strip()
        if not color:
            raise UserInputError("tab_color must be a hex color (#RRGGBB) or 'none'.")
        if color.lower() == "none":
            # An empty colour style with the field in the mask clears it.
            properties["tabColorStyle"] = {}
            parts.append("removed tab color")
        else:
            properties["tabColorStyle"] = {"rgbColor": _parse_hex_color(color)}
            parts.append(f"tab color #{color.lstrip('#').upper()}")
        fields.append("tabColorStyle")
    if show_gridlines is not None:
        properties["gridProperties"] = {"hideGridlines": not show_gridlines}
        fields.append("gridProperties.hideGridlines")
        parts.append("gridlines shown" if show_gridlines else "gridlines hidden")
    return properties, ",".join(fields), ", ".join(parts)


BORDER_SIDES = ("top", "bottom", "left", "right", "innerHorizontal", "innerVertical")
# Keys are normalized: lowercase with "_" and "-" removed, so "inner_horizontal",
# "inner-horizontal" and the API's own "innerHorizontal" all match.
BORDER_SIDE_ALIASES = {
    "all": BORDER_SIDES,
    "outer": ("top", "bottom", "left", "right"),
    "inner": ("innerHorizontal", "innerVertical"),
    "top": ("top",),
    "bottom": ("bottom",),
    "left": ("left",),
    "right": ("right",),
    "innerhorizontal": ("innerHorizontal",),
    "innervertical": ("innerVertical",),
}
BORDER_SIDE_NAMES = (
    "all",
    "outer",
    "inner",
    "top",
    "bottom",
    "left",
    "right",
    "inner_horizontal",
    "inner_vertical",
)
BORDER_STYLES = {"DOTTED", "DASHED", "SOLID", "SOLID_MEDIUM", "SOLID_THICK", "DOUBLE"}


def _build_update_borders_request(
    borders: str,
    border_style: Optional[str] = None,
    border_color: Optional[str] = None,
) -> tuple[dict, str]:
    """
    Build an updateBorders request. The caller sets its "range" once the
    GridRange is known, so input errors surface before any API call.

    Args:
        borders: Comma-separated sides: all, outer, inner, top, bottom, left,
            right, inner_horizontal, inner_vertical. "none" removes all borders.
        border_style: One of BORDER_STYLES. Defaults to SOLID.
        border_color: Hex color. Defaults to black.

    Returns:
        The request dict (without range) and a short human-readable summary.
    """
    tokens = [t.strip().lower() for t in borders.split(",") if t.strip()]
    if not tokens:
        raise UserInputError("borders must name at least one side.")
    style_given = bool(border_style and border_style.strip())
    color_given = bool(border_color and border_color.strip())

    if "none" in tokens:
        if tokens != ["none"]:
            raise UserInputError("borders='none' cannot be combined with sides.")
        if style_given or color_given:
            raise UserInputError(
                "borders='none' removes borders; drop border_style and border_color."
            )
        border: dict = {"style": "NONE"}
        sides = BORDER_SIDES
        summary = "borders removed"
    else:
        keys = [t.replace("_", "").replace("-", "") for t in tokens]
        unknown = [t for t, k in zip(tokens, keys) if k not in BORDER_SIDE_ALIASES]
        if unknown:
            raise UserInputError(
                f"Unknown border side(s) {unknown}. Use 'none' alone, or any of "
                f"{list(BORDER_SIDE_NAMES)}."
            )
        style = border_style.strip().upper() if style_given else "SOLID"
        if style not in BORDER_STYLES:
            raise UserInputError(
                f"border_style must be one of {sorted(BORDER_STYLES)}."
            )
        border = {
            "style": style,
            "color": _parse_hex_color(border_color)
            if color_given
            else {"red": 0.0, "green": 0.0, "blue": 0.0},
        }
        sides = [side for k in keys for side in BORDER_SIDE_ALIASES[k]]
        summary = f"{style} borders ({', '.join(tokens)})"
        if color_given:
            summary += f" in {border_color.strip()}"

    return {"updateBorders": {side: dict(border) for side in sides}}, summary


def _build_dropdown_request(
    dropdown_values: Optional[List[str]] = None,
    dropdown_strict: Optional[bool] = None,
    clear_dropdown: Optional[bool] = None,
) -> tuple[dict, str]:
    """
    Build a setDataValidation request that adds or removes a dropdown list.
    The caller sets its "range" once the GridRange is known, so input errors
    surface before any API call.

    Args:
        dropdown_values: Allowed values, shown as a dropdown (ONE_OF_LIST).
        dropdown_strict: Reject values outside the list (default True). False
            only shows a warning.
        clear_dropdown: Remove all data validation from the range instead
            (dropdowns, but also checkboxes and other rules).

    Returns:
        The request dict (without range) and a short human-readable summary.
    """
    if clear_dropdown:
        if dropdown_values is not None:
            raise UserInputError(
                "Pass either dropdown_values or clear_dropdown, not both."
            )
        return {"setDataValidation": {}}, "data validation removed"

    values = [str(v).strip() for v in (dropdown_values or [])]
    values = [v for v in values if v]
    if not values:
        raise UserInputError("dropdown_values must contain at least one value.")

    strict = dropdown_strict is not False
    request = {
        "setDataValidation": {
            "rule": {
                "condition": {
                    "type": "ONE_OF_LIST",
                    "values": [{"userEnteredValue": v} for v in values],
                },
                "strict": strict,
                "showCustomUi": True,
            },
        }
    }
    summary = f"dropdown [{', '.join(values)}]"
    if not strict:
        summary += " (warning only)"
    return request, summary


def _normalize_merge_type(
    merge_cells: Optional[bool], merge_type: Optional[str]
) -> Optional[str]:
    """Return the merge type to apply, or None when the call does not merge."""
    if merge_type is None:
        return "MERGE_ALL" if merge_cells else None
    if merge_cells is False:
        raise UserInputError(
            "Cannot specify merge_type when merge_cells is False (unmerging)."
        )
    normalized = merge_type.strip().upper()
    if normalized not in MERGE_TYPES:
        raise UserInputError(f"merge_type must be one of {list(MERGE_TYPES)}.")
    return normalized


def _build_merge_request(grid_range: dict, range_name: str, merge_type: str) -> dict:
    """Build a mergeCells request, rejecting ranges where any merge group is one cell."""
    rows = grid_range.get("endRowIndex", math.inf) - grid_range.get("startRowIndex", 0)
    cols = grid_range.get("endColumnIndex", math.inf) - grid_range.get(
        "startColumnIndex", 0
    )
    group_size = {
        "MERGE_ALL": rows * cols,
        "MERGE_COLUMNS": rows,
        "MERGE_ROWS": cols,
    }[merge_type]
    if group_size < 2:
        raise UserInputError(
            f"Cannot apply {merge_type} to '{range_name}': each merged group "
            "must span at least 2 cells."
        )
    return {"mergeCells": {"range": grid_range, "mergeType": merge_type}}


def _index_to_column(index: int) -> str:
    """
    Convert a zero-based column index to column letters (0 -> A, 25 -> Z, 26 -> AA).
    """
    if index < 0:
        raise UserInputError(f"Column index must be non-negative, got {index}.")

    result = []
    index += 1  # Convert to 1-based for calculation
    while index:
        index, remainder = divmod(index - 1, 26)
        result.append(chr(ord("A") + remainder))
    return "".join(reversed(result))


def _quote_sheet_title_for_a1(sheet_title: str) -> str:
    """
    Quote a sheet title for use in A1 notation if necessary.

    If the sheet title contains special characters or spaces, it is wrapped in single quotes.
    Any single quotes in the title are escaped by doubling them, as required by Google Sheets.
    """
    if SHEET_TITLE_SAFE_RE.fullmatch(sheet_title or ""):
        return sheet_title
    escaped = (sheet_title or "").replace("'", "''")
    return f"'{escaped}'"


def _format_a1_cell(sheet_title: str, row_index: int, col_index: int) -> str:
    """
    Format a cell reference in A1 notation given a sheet title and zero-based row/column indices.

    Args:
        sheet_title: The title of the sheet.
        row_index: Zero-based row index (0 for first row).
        col_index: Zero-based column index (0 for column A).

    Returns:
        A string representing the cell reference in A1 notation, e.g., 'Sheet1!B2'.
    """
    return f"{_quote_sheet_title_for_a1(sheet_title)}!{_index_to_column(col_index)}{row_index + 1}"


def _coerce_int(value: object, default: int = 0) -> int:
    """
    Safely convert a value to an integer, returning a default value if conversion fails.

    Args:
        value: The value to convert to int.
        default: The value to return if conversion fails (default is 0).

    Returns:
        The integer value of `value`, or `default` if conversion fails.
    """
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _is_sheets_error_token(value: object) -> bool:
    """
    Detect whether a cell value represents a Google Sheets error token (e.g., #ERROR!, #NAME?, #REF!, #N/A).

    Returns True if the value is a string that starts with '#' and ends with '!' or '?', or is exactly '#N/A'.
    """
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate.startswith("#"):
        return False
    upper_candidate = candidate.upper()
    if upper_candidate == "#N/A":
        return True
    return upper_candidate.endswith(("!", "?"))


def _values_contain_sheets_errors(values: List[List[object]]) -> bool:
    """
    Check whether a 2D array of cell values contains any Google Sheets error tokens.

    Args:
        values: A 2D list of cell values (as returned from the Sheets API).

    Returns:
        True if any cell contains a Google Sheets error token, False otherwise.
    """
    for row in values:
        for cell in row:
            if _is_sheets_error_token(cell):
                return True
    return False


def _a1_range_for_values(a1_range: str, values: List[List[object]]) -> Optional[str]:
    """
    Compute a tight A1 range for a returned values matrix.

    This helps keep follow-up includeGridData payloads small vs. using a wide requested range.
    Only applies when the A1 range has an explicit starting cell (e.g., 'Sheet1!B2:D10').
    """
    sheet_name, range_part = _split_sheet_and_range(a1_range)
    if not range_part:
        return None

    start_part = range_part.split(":", 1)[0]
    try:
        start_col, start_row = _parse_a1_part(start_part)
    except UserInputError:
        return None
    if start_col is None or start_row is None:
        return None

    height = len(values)
    width = max((len(row) for row in values), default=0)
    if height <= 0 or width <= 0:
        return None

    end_row = start_row + height - 1
    end_col = start_col + width - 1

    start_label = f"{_index_to_column(start_col)}{start_row + 1}"
    end_label = f"{_index_to_column(end_col)}{end_row + 1}"
    range_ref = (
        start_label if start_label == end_label else f"{start_label}:{end_label}"
    )

    if sheet_name:
        return f"{_quote_sheet_title_for_a1(sheet_name)}!{range_ref}"
    return range_ref


def _values_start(a1_range: str) -> Optional[tuple[int, int]]:
    """Return the zero-based (column, row) of an A1 range's first cell, else None."""
    _, range_part = _split_sheet_and_range(a1_range)
    if not range_part:
        return None
    try:
        start_col, start_row = _parse_a1_part(range_part.split(":", 1)[0])
    except UserInputError:
        return None
    # A bare "Totals" is a named range, not column TOTALS.
    if ":" not in range_part and (start_col is None or start_row is None):
        return None
    if start_col is None and start_row is None:
        return None
    return start_col or 0, start_row or 0


_TSV_ESCAPES = str.maketrans({"\\": "\\\\", "\t": "\\t", "\r": "\\r", "\n": "\\n"})


def _format_sheet_values_rows(a1_range: str, values: List[List[object]]) -> str:
    """Render values as lines of sheet row number, then tab-separated cells."""
    start = _values_start(a1_range)
    if start is None:
        start_col, start_row = 0, 0
        legend = "Each line: row number within the range, then tab-separated cells."
    else:
        start_col, start_row = start
        legend = (
            "Each line: sheet row number, then tab-separated cells from column "
            f"{_index_to_column(start_col)}."
        )

    lines = []
    escaped = False
    for offset, row in enumerate(values):
        cells = ["" if cell is None else str(cell) for cell in row]
        while cells and cells[-1] == "":
            cells.pop()
        escaped_cells = [cell.translate(_TSV_ESCAPES) for cell in cells]
        escaped = escaped or escaped_cells != cells
        lines.append("\t".join([str(start_row + offset + 1), *escaped_cells]))

    if escaped:
        legend += (
            " Tabs, line breaks and backslashes inside a cell are shown as \\t, "
            "\\n, \\r and \\\\."
        )
    return "\n".join([legend, *lines])


def _a1_range_cell_count(a1_range: str) -> Optional[int]:
    """
    Return cell count for an explicit rectangular A1 range (e.g. A1:C10).

    Returns None when the range is open-ended or otherwise does not include
    both row and column bounds.
    """
    _, range_part = _split_sheet_and_range(a1_range)
    if not range_part:
        return None

    if ":" in range_part:
        start_part, end_part = range_part.split(":", 1)
    else:
        start_part = end_part = range_part

    try:
        start_col, start_row = _parse_a1_part(start_part)
        end_col, end_row = _parse_a1_part(end_part)
    except UserInputError:
        return None

    if None in (start_col, start_row, end_col, end_row):
        return None
    if end_col < start_col or end_row < start_row:
        return None

    return (end_col - start_col + 1) * (end_row - start_row + 1)


def _extract_cell_errors_from_grid(spreadsheet: dict) -> list[dict[str, Optional[str]]]:
    """
    Extracts error information from spreadsheet grid data.

    Iterates through the sheets and their grid data in the provided spreadsheet dictionary,
    collecting all cell errors. Returns a list of dictionaries, each containing:
        - "cell": the A1 notation of the cell with the error,
        - "type": the error type (e.g., "ERROR", "N/A"),
        - "message": the error message, if available.

    Args:
        spreadsheet (dict): The spreadsheet data as returned by the Sheets API with grid data included.

    Returns:
        list[dict[str, Optional[str]]]: List of error details for each cell with an error.
    """
    errors: list[dict[str, Optional[str]]] = []
    for sheet in spreadsheet.get("sheets", []) or []:
        sheet_title = sheet.get("properties", {}).get("title") or "Unknown"
        for grid in sheet.get("data", []) or []:
            start_row = _coerce_int(grid.get("startRow"), default=0)
            start_col = _coerce_int(grid.get("startColumn"), default=0)
            for row_offset, row_data in enumerate(grid.get("rowData", []) or []):
                if not row_data:
                    continue
                for col_offset, cell_data in enumerate(
                    row_data.get("values", []) or []
                ):
                    if not cell_data:
                        continue
                    error_value = (cell_data.get("effectiveValue") or {}).get(
                        "errorValue"
                    ) or None
                    if not error_value:
                        continue
                    errors.append(
                        {
                            "cell": _format_a1_cell(
                                sheet_title,
                                start_row + row_offset,
                                start_col + col_offset,
                            ),
                            "type": error_value.get("type"),
                            "message": error_value.get("message"),
                        }
                    )
    return errors


def _extract_cell_hyperlinks_from_grid(spreadsheet: dict) -> list[dict[str, str]]:
    """
    Extract hyperlink URLs from spreadsheet grid data.

    Returns a list of dictionaries with:
        - "cell": cell A1 reference
        - "url": hyperlink URL

    For rich text cells, this includes URLs from both `CellData.hyperlink`
    and `textFormatRuns[].format.link.uri`.
    """
    hyperlinks: list[dict[str, str]] = []
    for sheet in spreadsheet.get("sheets", []) or []:
        sheet_title = sheet.get("properties", {}).get("title") or "Unknown"
        for grid in sheet.get("data", []) or []:
            start_row = _coerce_int(grid.get("startRow"), default=0)
            start_col = _coerce_int(grid.get("startColumn"), default=0)
            for row_offset, row_data in enumerate(grid.get("rowData", []) or []):
                if not row_data:
                    continue
                for col_offset, cell_data in enumerate(
                    row_data.get("values", []) or []
                ):
                    if not cell_data:
                        continue
                    cell_urls: list[str] = []
                    seen_urls: set[str] = set()

                    hyperlink = cell_data.get("hyperlink")
                    if (
                        isinstance(hyperlink, str)
                        and hyperlink
                        and hyperlink not in seen_urls
                    ):
                        seen_urls.add(hyperlink)
                        cell_urls.append(hyperlink)

                    for text_run in cell_data.get("textFormatRuns", []) or []:
                        if not isinstance(text_run, dict):
                            continue
                        link_uri = (
                            (text_run.get("format") or {}).get("link") or {}
                        ).get("uri")
                        if not isinstance(link_uri, str) or not link_uri:
                            continue
                        if link_uri in seen_urls:
                            continue
                        seen_urls.add(link_uri)
                        cell_urls.append(link_uri)

                    if not cell_urls:
                        continue
                    cell_ref = _format_a1_cell(
                        sheet_title, start_row + row_offset, start_col + col_offset
                    )
                    for url in cell_urls:
                        hyperlinks.append({"cell": cell_ref, "url": url})
    return hyperlinks


async def _fetch_detailed_sheet_errors(
    service, spreadsheet_id: str, a1_range: str
) -> list[dict[str, Optional[str]]]:
    response = await asyncio.to_thread(
        service.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            ranges=[a1_range],
            includeGridData=True,
            fields="sheets(properties(title),data(startRow,startColumn,rowData(values(effectiveValue(errorValue(type,message))))))",
        )
        .execute
    )
    return _extract_cell_errors_from_grid(response)


async def _fetch_sheet_hyperlinks(
    service, spreadsheet_id: str, a1_range: str
) -> list[dict[str, str]]:
    response = await asyncio.to_thread(
        service.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            ranges=[a1_range],
            includeGridData=True,
            fields="sheets(properties(title),data(startRow,startColumn,rowData(values(hyperlink,textFormatRuns(format(link(uri)))))))",
        )
        .execute
    )
    return _extract_cell_hyperlinks_from_grid(response)


def _format_sheet_error_section(
    *, errors: list[dict[str, Optional[str]]], range_label: str, max_details: int = 25
) -> str:
    """
    Format a list of cell error information into a human-readable section.

    Args:
        errors: A list of dictionaries, each containing details about a cell error,
            including the cell location, error type, and message.
        range_label: A string label for the range in which the errors occurred.
        max_details: The maximum number of error details to include in the output.
            If the number of errors exceeds this value, the output will be truncated
            and a summary line will indicate how many additional errors were omitted.

    Returns:
        A formatted string listing the cell errors in a human-readable format.
        If there are no errors, returns an empty string.
    """
    # Limit the number of error details to 25 for performance and readability.
    if not errors:
        return ""

    lines = []
    for item in errors[:max_details]:
        cell = item.get("cell") or "(unknown cell)"
        error_type = item.get("type")
        message = item.get("message")
        if error_type and message:
            lines.append(f"- {cell}: {error_type} — {message}")
        elif message:
            lines.append(f"- {cell}: {message}")
        elif error_type:
            lines.append(f"- {cell}: {error_type}")
        else:
            lines.append(f"- {cell}: (unknown error)")

    suffix = (
        f"\n... and {len(errors) - max_details} more errors"
        if len(errors) > max_details
        else ""
    )
    return (
        f"\n\nDetailed cell errors in range '{range_label}':\n"
        + "\n".join(lines)
        + suffix
    )


def _format_sheet_hyperlink_section(
    *, hyperlinks: list[dict[str, str]], range_label: str, max_details: int = 25
) -> str:
    """
    Format a list of cell hyperlinks into a human-readable section.
    """
    if not hyperlinks:
        return ""

    lines = []
    for item in hyperlinks[:max_details]:
        cell = item.get("cell") or "(unknown cell)"
        url = item.get("url") or "(missing url)"
        lines.append(f"- {cell}: {url}")

    suffix = (
        f"\n... and {len(hyperlinks) - max_details} more hyperlinks"
        if len(hyperlinks) > max_details
        else ""
    )
    return f"\n\nHyperlinks in range '{range_label}':\n" + "\n".join(lines) + suffix


def _color_to_hex(color: Optional[dict]) -> Optional[str]:
    """
    Convert a Sheets color object back to #RRGGBB hex string for display.
    """
    if not color:
        return None

    def _component(value: Optional[float]) -> int:
        try:
            # Clamp and round to nearest integer in 0-255
            return max(0, min(255, int(round(float(value or 0) * 255))))
        except (TypeError, ValueError):
            return 0

    red = _component(color.get("red"))
    green = _component(color.get("green"))
    blue = _component(color.get("blue"))
    return f"#{red:02X}{green:02X}{blue:02X}"


def _grid_range_to_a1(grid_range: dict, sheet_titles: dict[int, str]) -> str:
    """
    Convert a GridRange to an A1-like string using known sheet titles.
    Falls back to the sheet ID if the title is unknown.
    """
    sheet_id = grid_range.get("sheetId")
    if sheet_id is None and 0 in sheet_titles:
        sheet_id = 0
    sheet_title = _quote_sheet_title_for_a1(
        sheet_titles.get(sheet_id, f"Sheet {sheet_id}")
    )

    start_row = grid_range.get("startRowIndex")
    end_row = grid_range.get("endRowIndex")
    start_col = grid_range.get("startColumnIndex")
    end_col = grid_range.get("endColumnIndex")

    # If nothing is specified, treat as the whole sheet.
    if start_row is None and end_row is None and start_col is None and end_col is None:
        return sheet_title

    if end_row is not None and start_row is None:
        start_row = 0
    if end_col is not None and start_col is None:
        start_col = 0

    def row_label(idx: Optional[int]) -> str:
        return str(idx + 1) if idx is not None else ""

    def col_label(idx: Optional[int]) -> str:
        return _index_to_column(idx) if idx is not None else ""

    start_label = f"{col_label(start_col)}{row_label(start_row)}"
    # end indices in GridRange are exclusive; subtract 1 for display
    end_label = f"{col_label(end_col - 1 if end_col is not None else None)}{row_label(end_row - 1 if end_row is not None else None)}"

    if start_label and end_label:
        # Collapse to a single label only for a bounded single cell (both a
        # column and a row). Column-only (e.g. "A") or row-only (e.g. "1")
        # ranges must keep the "start:end" form to stay valid A1 (A:A, 1:1).
        is_single_cell = start_col is not None and start_row is not None
        range_ref = (
            start_label
            if start_label == end_label and is_single_cell
            else f"{start_label}:{end_label}"
        )
    else:
        range_ref = start_label

    return f"{sheet_title}!{range_ref}"


def _summarize_conditional_rule(
    rule: dict, index: int, sheet_titles: dict[int, str]
) -> str:
    """
    Produce a concise human-readable summary of a conditional formatting rule.
    """
    ranges = rule.get("ranges", [])
    range_labels = [_grid_range_to_a1(rng, sheet_titles) for rng in ranges] or [
        "(no range)"
    ]

    if "booleanRule" in rule:
        boolean_rule = rule["booleanRule"]
        condition = boolean_rule.get("condition", {})
        cond_type = condition.get("type", "UNKNOWN")
        cond_values = [
            val.get("userEnteredValue")
            for val in condition.get("values", [])
            if isinstance(val, dict) and "userEnteredValue" in val
        ]
        value_desc = f" values={cond_values}" if cond_values else ""

        fmt = boolean_rule.get("format", {})
        fmt_parts = []
        bg_hex = _color_to_hex(fmt.get("backgroundColor"))
        if bg_hex:
            fmt_parts.append(f"bg {bg_hex}")
        fg_hex = _color_to_hex(fmt.get("textFormat", {}).get("foregroundColor"))
        if fg_hex:
            fmt_parts.append(f"text {fg_hex}")
        fmt_desc = ", ".join(fmt_parts) if fmt_parts else "no format"

        return f"[{index}] {cond_type}{value_desc} -> {fmt_desc} on {', '.join(range_labels)}"

    if "gradientRule" in rule:
        gradient_rule = rule["gradientRule"]
        points = []
        for point_name in ("minpoint", "midpoint", "maxpoint"):
            point = gradient_rule.get(point_name)
            if not point:
                continue
            color_hex = _color_to_hex(point.get("color"))
            type_desc = point.get("type", point_name)
            value_desc = point.get("value")
            point_desc = type_desc
            if value_desc:
                point_desc += f":{value_desc}"
            if color_hex:
                point_desc += f" {color_hex}"
            points.append(point_desc)
        gradient_desc = " | ".join(points) if points else "gradient"
        return f"[{index}] gradient -> {gradient_desc} on {', '.join(range_labels)}"

    return f"[{index}] (unknown rule) on {', '.join(range_labels)}"


def _format_conditional_rules_section(
    sheet_title: str,
    rules: List[dict],
    sheet_titles: dict[int, str],
    indent: str = "  ",
) -> str:
    """
    Build a multi-line string describing conditional formatting rules for a sheet.
    """
    if not rules:
        return f'{indent}Conditional formats for "{sheet_title}": none.'

    lines = [f'{indent}Conditional formats for "{sheet_title}" ({len(rules)}):']
    for idx, rule in enumerate(rules):
        lines.append(
            f"{indent}  {_summarize_conditional_rule(rule, idx, sheet_titles)}"
        )
    return "\n".join(lines)


CONDITION_TYPES = {
    "NUMBER_GREATER",
    "NUMBER_GREATER_THAN_EQ",
    "NUMBER_LESS",
    "NUMBER_LESS_THAN_EQ",
    "NUMBER_EQ",
    "NUMBER_NOT_EQ",
    "TEXT_CONTAINS",
    "TEXT_NOT_CONTAINS",
    "TEXT_STARTS_WITH",
    "TEXT_ENDS_WITH",
    "TEXT_EQ",
    "DATE_BEFORE",
    "DATE_ON_OR_BEFORE",
    "DATE_AFTER",
    "DATE_ON_OR_AFTER",
    "DATE_EQ",
    "DATE_NOT_EQ",
    "DATE_BETWEEN",
    "DATE_NOT_BETWEEN",
    "NOT_BLANK",
    "BLANK",
    "CUSTOM_FORMULA",
    "ONE_OF_RANGE",
}

GRADIENT_POINT_TYPES = {"MIN", "MAX", "NUMBER", "PERCENT", "PERCENTILE"}


async def _fetch_sheets_with_rules(
    service, spreadsheet_id: str
) -> tuple[List[dict], dict[int, str]]:
    """
    Fetch sheets with titles and conditional format rules in a single request.
    """
    response = await asyncio.to_thread(
        service.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            fields="sheets(properties(sheetId,title),conditionalFormats)",
        )
        .execute
    )
    sheets = response.get("sheets", []) or []
    sheet_titles: dict[int, str] = {}
    for sheet in sheets:
        props = sheet.get("properties", {})
        sid = props.get("sheetId")
        if sid is not None:
            sheet_titles[sid] = props.get("title", f"Sheet {sid}")
    return sheets, sheet_titles


def _select_sheet(sheets: List[dict], sheet_name: Optional[str]) -> dict:
    """
    Select a sheet by name, or default to the first sheet if name is not provided.
    """
    if not sheets:
        raise UserInputError("Spreadsheet has no sheets.")

    if sheet_name is None:
        return sheets[0]

    for sheet in sheets:
        if sheet.get("properties", {}).get("title") == sheet_name:
            return sheet

    available_titles = [
        sheet.get("properties", {}).get("title", "Untitled") for sheet in sheets
    ]
    raise UserInputError(
        f"Sheet '{sheet_name}' not found. Available sheets: {', '.join(available_titles)}."
    )


async def _copy_paste_range(
    service,
    spreadsheet_id: str,
    source_range: str,
    destination_range: str,
    paste_type: str,
) -> str:
    """Copy source_range onto destination_range with a copyPaste request; return the paste type used."""
    normalized = paste_type.strip().upper()
    if normalized not in PASTE_TYPES:
        raise UserInputError(f"paste_type must be one of {list(PASTE_TYPES)}.")

    metadata = await asyncio.to_thread(
        service.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            fields="sheets(properties(sheetId,title,hidden))",
        )
        .execute
    )
    sheets = sorted(
        metadata.get("sheets", []),
        key=lambda sheet: sheet.get("properties", {}).get("hidden", False),
    )
    destination = _parse_a1_range(destination_range, sheets)
    if set(destination) == {"sheetId"}:
        raise UserInputError("range_name must include a row or column to paste into.")
    request = {
        "copyPaste": {
            "source": _parse_a1_range(source_range, sheets),
            "destination": destination,
            "pasteType": normalized,
        }
    }
    await asyncio.to_thread(
        service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [request]})
        .execute
    )
    return normalized


DELIMITED_FILE_DELIMITERS = {".csv": ",", ".tsv": "\t"}


def _read_delimited_file_values(file_path: str) -> List[List[str]]:
    """Read a local .csv or .tsv file into rows of cell strings."""
    try:
        binary = open_validated_file(file_path)
    except NotARegularFileError as exc:
        raise UserInputError(f"file_path is not a file: {file_path}") from exc
    with io.TextIOWrapper(binary, encoding="utf-8-sig", newline="") as handle:
        delimiter = DELIMITED_FILE_DELIMITERS.get(Path(handle.name).suffix.lower())
        if delimiter is None:
            raise UserInputError(
                "file_path must be a .csv or .tsv file; convert other formats with "
                "import_to_google_sheets."
            )
        try:
            rows = list(csv.reader(handle, delimiter=delimiter, strict=True))
        except UnicodeDecodeError as exc:
            raise UserInputError(f"file_path must be UTF-8 text: {exc}") from exc
        except csv.Error as exc:
            raise UserInputError(
                f"Could not parse file_path as delimited text: {exc}"
            ) from exc
    if not any(rows):
        raise UserInputError(f"file_path has no rows to write: {file_path}")
    return rows


async def _copy_sheet_to_spreadsheet(
    service,
    spreadsheet_id: str,
    sheet_id: int,
    destination_spreadsheet_id: str,
    sheet_name: Optional[str],
    insert_sheet_index: Optional[int],
) -> dict:
    """Copy a sheet into another spreadsheet with an optional title and index; return its properties."""
    new_props = await asyncio.to_thread(
        service.spreadsheets()
        .sheets()
        .copyTo(
            spreadsheetId=spreadsheet_id,
            sheetId=sheet_id,
            body={"destinationSpreadsheetId": destination_spreadsheet_id},
        )
        .execute
    )

    updates: dict[str, Any] = {}
    if sheet_name is not None:
        updates["title"] = sheet_name
    if insert_sheet_index is not None:
        updates["index"] = insert_sheet_index
    if not updates:
        return new_props

    new_id = new_props["sheetId"]
    update_request = {
        "updateSheetProperties": {
            "properties": {"sheetId": new_id, **updates},
            "fields": ",".join(updates),
        }
    }
    try:
        await asyncio.to_thread(
            service.spreadsheets()
            .batchUpdate(
                spreadsheetId=destination_spreadsheet_id,
                body={"requests": [update_request]},
            )
            .execute
        )
    except Exception:
        try:
            await asyncio.to_thread(
                service.spreadsheets()
                .batchUpdate(
                    spreadsheetId=destination_spreadsheet_id,
                    body={"requests": [{"deleteSheet": {"sheetId": new_id}}]},
                )
                .execute
            )
        except Exception as cleanup_error:
            raise RuntimeError(
                f"Copied sheet '{new_props['title']}' (ID: {new_id}) to spreadsheet "
                f"{destination_spreadsheet_id} but could not set its title or index; "
                "delete or rename it before retrying."
            ) from cleanup_error
        raise
    return {**new_props, **updates}


def _parse_condition_values(
    condition_values: Optional[Union[str, List[Union[str, int, float]]]],
) -> Optional[List[Union[str, int, float]]]:
    """
    Normalize and validate condition_values into a list of strings/numbers.
    """
    parsed = condition_values
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except json.JSONDecodeError as exc:
            raise UserInputError(
                "condition_values must be a list or a JSON-encoded list (e.g., '[\"=$B2>1000\"]')."
            ) from exc

    if parsed is not None and not isinstance(parsed, list):
        parsed = [parsed]

    if parsed:
        for idx, val in enumerate(parsed):
            if not isinstance(val, (str, int, float)):
                raise UserInputError(
                    f"condition_values[{idx}] must be a string or number, got {type(val).__name__}."
                )

    return parsed


def _parse_gradient_points(
    gradient_points: Optional[Union[str, List[dict]]],
) -> Optional[List[dict]]:
    """
    Normalize gradient points into a list of dicts with type/value/color.
    Each point must have a 'type' (MIN, MAX, NUMBER, PERCENT, PERCENTILE) and a color.
    """
    if gradient_points is None:
        return None

    parsed = gradient_points
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except json.JSONDecodeError as exc:
            raise UserInputError(
                "gradient_points must be a list or JSON-encoded list of points "
                '(e.g., \'[{"type":"MIN","color":"#ffffff"}, {"type":"MAX","color":"#ff0000"}]\').'
            ) from exc

    if not isinstance(parsed, list):
        raise UserInputError("gradient_points must be a list of point objects.")

    if len(parsed) < 2 or len(parsed) > 3:
        raise UserInputError("Provide 2 or 3 gradient points (min/max or min/mid/max).")

    normalized_points: List[dict] = []
    for idx, point in enumerate(parsed):
        if not isinstance(point, dict):
            raise UserInputError(
                f"gradient_points[{idx}] must be an object with type/color."
            )

        point_type = point.get("type")
        if not point_type or point_type.upper() not in GRADIENT_POINT_TYPES:
            raise UserInputError(
                f"gradient_points[{idx}].type must be one of {sorted(GRADIENT_POINT_TYPES)}."
            )
        color_raw = point.get("color")
        color_dict = (
            _parse_hex_color(color_raw)
            if not isinstance(color_raw, dict)
            else color_raw
        )
        if not color_dict:
            raise UserInputError(f"gradient_points[{idx}].color is required.")

        normalized = {"type": point_type.upper(), "color": color_dict}
        if "value" in point and point["value"] is not None:
            normalized["value"] = str(point["value"])
        normalized_points.append(normalized)

    return normalized_points


def _build_boolean_rule(
    ranges: List[dict],
    condition_type: str,
    condition_values: Optional[List[Union[str, int, float]]],
    background_color: Optional[str],
    text_color: Optional[str],
) -> tuple[dict, str]:
    """
    Build a Sheets boolean conditional formatting rule payload.
    Returns the rule and the normalized condition type.
    """
    if not background_color and not text_color:
        raise UserInputError(
            "Provide at least one of background_color or text_color for the rule format."
        )

    cond_type_normalized = condition_type.upper()
    if cond_type_normalized not in CONDITION_TYPES:
        raise UserInputError(
            f"condition_type must be one of {sorted(CONDITION_TYPES)}."
        )

    condition = {"type": cond_type_normalized}
    if condition_values:
        condition["values"] = [
            {"userEnteredValue": str(value)} for value in condition_values
        ]

    bg_color_parsed = _parse_hex_color(background_color)
    text_color_parsed = _parse_hex_color(text_color)

    format_obj = {}
    if bg_color_parsed:
        format_obj["backgroundColor"] = bg_color_parsed
    if text_color_parsed:
        format_obj["textFormat"] = {"foregroundColor": text_color_parsed}

    return (
        {
            "ranges": ranges,
            "booleanRule": {
                "condition": condition,
                "format": format_obj,
            },
        },
        cond_type_normalized,
    )


def _build_gradient_rule(
    ranges: List[dict],
    gradient_points: List[dict],
) -> dict:
    """
    Build a Sheets gradient conditional formatting rule payload.
    """
    rule_body: dict = {"ranges": ranges, "gradientRule": {}}
    if len(gradient_points) == 2:
        rule_body["gradientRule"]["minpoint"] = gradient_points[0]
        rule_body["gradientRule"]["maxpoint"] = gradient_points[1]
    else:
        rule_body["gradientRule"]["minpoint"] = gradient_points[0]
        rule_body["gradientRule"]["midpoint"] = gradient_points[1]
        rule_body["gradientRule"]["maxpoint"] = gradient_points[2]
    return rule_body


def _extract_cell_notes_from_grid(spreadsheet: dict) -> list[dict[str, str]]:
    """
    Extract cell notes from spreadsheet grid data.

    Returns a list of dictionaries with:
        - "cell": cell A1 reference
        - "note": the note text
    """
    notes: list[dict[str, str]] = []
    for sheet in spreadsheet.get("sheets", []) or []:
        sheet_title = sheet.get("properties", {}).get("title") or "Unknown"
        for grid in sheet.get("data", []) or []:
            start_row = _coerce_int(grid.get("startRow"), default=0)
            start_col = _coerce_int(grid.get("startColumn"), default=0)
            for row_offset, row_data in enumerate(grid.get("rowData", []) or []):
                if not row_data:
                    continue
                for col_offset, cell_data in enumerate(
                    row_data.get("values", []) or []
                ):
                    if not cell_data:
                        continue
                    note = cell_data.get("note")
                    if not note:
                        continue
                    notes.append(
                        {
                            "cell": _format_a1_cell(
                                sheet_title,
                                start_row + row_offset,
                                start_col + col_offset,
                            ),
                            "note": note,
                        }
                    )
    return notes


async def _fetch_sheet_notes(
    service, spreadsheet_id: str, a1_range: str
) -> list[dict[str, str]]:
    """Fetch cell notes for the given range via spreadsheets.get with includeGridData."""
    response = await asyncio.to_thread(
        service.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            ranges=[a1_range],
            includeGridData=True,
            fields="sheets(properties(title),data(startRow,startColumn,rowData(values(note))))",
        )
        .execute
    )
    return _extract_cell_notes_from_grid(response)


def _format_sheet_notes_section(
    *, notes: list[dict[str, str]], range_label: str, max_details: int = 25
) -> str:
    """
    Format a list of cell notes into a human-readable section.
    """
    if not notes:
        return ""

    lines = []
    for item in notes[:max_details]:
        cell = item.get("cell") or "(unknown cell)"
        note = item.get("note") or "(empty note)"
        lines.append(f"- {cell}: {note}")

    suffix = (
        f"\n... and {len(notes) - max_details} more notes"
        if len(notes) > max_details
        else ""
    )
    return f"\n\nCell notes in range '{range_label}':\n" + "\n".join(lines) + suffix


def _describe_data_validation(rule: dict[str, Any]) -> str:
    """Describe a DataValidationRule as e.g. 'ONE_OF_LIST: "Yes", "No" (strict)'."""
    condition = rule.get("condition") or {}
    text = condition.get("type") or "UNKNOWN"
    values = [
        json.dumps(
            str(value.get("userEnteredValue") or value.get("relativeDate") or ""),
            ensure_ascii=False,
        )
        for value in condition.get("values") or []
    ]
    if values:
        text += ": " + ", ".join(values)
    if rule.get("strict"):
        text += " (strict)"
    if rule.get("inputMessage"):
        text += f" (help: {json.dumps(rule['inputMessage'], ensure_ascii=False)})"
    return text


def _extract_cell_validation_from_grid(
    spreadsheet: dict[str, Any],
) -> list[dict[str, str]]:
    """Return {"range", "rule"} entries, merging a rule's consecutive rows in a column."""
    runs: list[dict[str, Any]] = []
    open_runs: dict[tuple[str, int, str], dict[str, Any]] = {}
    for sheet in spreadsheet.get("sheets", []) or []:
        sheet_title = sheet.get("properties", {}).get("title") or "Unknown"
        for grid in sheet.get("data", []) or []:
            start_row = _coerce_int(grid.get("startRow"), default=0)
            start_col = _coerce_int(grid.get("startColumn"), default=0)
            for row_offset, row_data in enumerate(grid.get("rowData", []) or []):
                for col_offset, cell_data in enumerate(
                    (row_data or {}).get("values", []) or []
                ):
                    rule = (cell_data or {}).get("dataValidation")
                    if not rule:
                        continue
                    row = start_row + row_offset
                    col = start_col + col_offset
                    key = (sheet_title, col, json.dumps(rule, sort_keys=True))
                    run = open_runs.get(key)
                    if run and run["end_row"] == row - 1:
                        run["end_row"] = row
                        continue
                    run = {
                        "sheet": sheet_title,
                        "col": col,
                        "rule": _describe_data_validation(rule),
                        "start_row": row,
                        "end_row": row,
                    }
                    open_runs[key] = run
                    runs.append(run)

    rules: list[dict[str, str]] = []
    for run in runs:
        cell_range = _format_a1_cell(run["sheet"], run["start_row"], run["col"])
        if run["end_row"] != run["start_row"]:
            cell_range += f":{_index_to_column(run['col'])}{run['end_row'] + 1}"
        rules.append({"range": cell_range, "rule": run["rule"]})
    return rules


def _format_sheet_validation_section(
    *, rules: list[dict[str, str]], range_label: str, max_details: int = 25
) -> str:
    """Format data validation rules into a human-readable section."""
    if not rules:
        return ""

    lines = [f"- {item['range']}: {item['rule']}" for item in rules[:max_details]]
    suffix = (
        f"\n... and {len(rules) - max_details} more validation ranges"
        if len(rules) > max_details
        else ""
    )
    return (
        f"\n\nData validation in range '{range_label}':\n" + "\n".join(lines) + suffix
    )


async def _fetch_validation_section(
    service: Any,
    spreadsheet_id: str,
    requested_range: str,
    values: List[List[object]],
) -> str:
    """Fetch data validation rules as a formatted section.

    Reads the requested range, since validation often sits on blank cells that
    ``values.get`` leaves out, and falls back to the populated range when the
    requested one is open-ended or over the cell cap.
    """
    target = requested_range
    cell_count = _a1_range_cell_count(target)
    if cell_count is None or cell_count > MAX_GRID_METADATA_CELLS:
        target = _a1_range_for_values(requested_range, values)
        cell_count = _a1_range_cell_count(target) if target else None
    if cell_count is None or cell_count > MAX_GRID_METADATA_CELLS:
        return (
            f"\n\nData validation was not read for range '{requested_range}': "
            f"pass a range of at most {MAX_GRID_METADATA_CELLS} cells."
        )

    try:
        response = await asyncio.to_thread(
            service.spreadsheets()
            .get(
                spreadsheetId=spreadsheet_id,
                ranges=[target],
                includeGridData=True,
                fields=(
                    "sheets(properties(title),data(startRow,startColumn,"
                    "rowData(values(dataValidation))))"
                ),
            )
            .execute
        )
    except Exception as exc:
        logger.warning(
            "[read_sheet_values] Failed fetching data validation for range '%s': %s",
            target,
            exc,
        )
        return f"\n\nData validation could not be read for range '{target}'."

    return _format_sheet_validation_section(
        rules=_extract_cell_validation_from_grid(response), range_label=target
    )


async def _fetch_cell_formulas(
    service,
    spreadsheet_id: str,
    resolved_range: str,
) -> tuple[str, List[List[object]]]:
    """Fetch formula strings for cells in the given range.

    Makes a second values().get() call with valueRenderOption="FORMULA" and
    returns a formatted section listing any cells whose value starts with "=".
    Cells containing plain values are silently skipped.

    Returns an empty section and empty values list if the request fails.
    """
    try:
        result = await asyncio.to_thread(
            service.spreadsheets()
            .values()
            .get(
                spreadsheetId=spreadsheet_id,
                range=resolved_range,
                valueRenderOption="FORMULA",
            )
            .execute
        )
    except Exception as exc:
        logger.warning(
            "[read_sheet_values] Failed fetching formula values for range '%s': %s",
            resolved_range,
            exc,
        )
        return "", []

    formula_values = result.get("values", [])
    formulas: list[dict[str, str]] = []

    sheet_name, range_part = _split_sheet_and_range(resolved_range)
    start_part = range_part.split(":")[0] if ":" in range_part else range_part
    start_col_idx, start_row_idx = _parse_a1_part(start_part)
    base_col = start_col_idx if start_col_idx is not None else 0
    base_row = start_row_idx if start_row_idx is not None else 0

    for row_offset, formula_row in enumerate(formula_values):
        for col_offset, cell_value in enumerate(formula_row):
            if isinstance(cell_value, str) and cell_value.startswith("="):
                abs_col = base_col + col_offset
                abs_row = base_row + row_offset
                cell_ref = f"{_index_to_column(abs_col)}{abs_row + 1}"
                if sheet_name:
                    cell_ref = f"{_quote_sheet_title_for_a1(sheet_name)}!{cell_ref}"
                formulas.append({"cell": cell_ref, "formula": cell_value})

    return (
        _format_sheet_formula_section(formulas=formulas, range_label=resolved_range),
        formula_values,
    )


def _format_sheet_formula_section(
    *, formulas: list[dict[str, str]], range_label: str, max_details: int = 50
) -> str:
    """Format a list of formula cells into a human-readable section."""
    if not formulas:
        return ""

    lines = []
    for item in formulas[:max_details]:
        cell = item.get("cell") or "(unknown cell)"
        formula = item.get("formula") or "(empty formula)"
        lines.append(f"- {cell}: {formula}")

    suffix = (
        f"\n... and {len(formulas) - max_details} more formula cells"
        if len(formulas) > max_details
        else ""
    )
    return f"\n\nFormula cells in range '{range_label}':\n" + "\n".join(lines) + suffix


async def _fetch_grid_metadata(
    service,
    spreadsheet_id: str,
    resolved_range: str,
    values: List[List[object]],
    include_hyperlinks: bool = False,
    include_notes: bool = False,
    include_smart_chips: bool = False,
) -> tuple[str, str, str]:
    """Fetch hyperlinks, notes, and/or smart chips for a range via a single spreadsheets.get call.

    Computes tight range bounds, enforces the cell-count cap, builds a combined
    ``fields`` selector so only one API round-trip is needed when multiple flags are
    ``True``, then parses the response into formatted output sections.

    Returns:
        (hyperlink_section, notes_section, smart_chips_section) — each is an empty string when the
        corresponding flag is ``False`` or no data was found. When the data was not read, the
        first one says so for every requested kind.
    """
    if not include_hyperlinks and not include_notes and not include_smart_chips:
        return "", "", ""

    def unread(range_label: str, problem: str) -> tuple[str, str, str]:
        """Report ``problem`` once, naming every requested kind of metadata."""
        requested = (
            ("hyperlinks", include_hyperlinks),
            ("cell notes", include_notes),
            ("smart chips", include_smart_chips),
        )
        kinds = ", ".join(name for name, wanted in requested if wanted)
        return f"\n\nNot read for range '{range_label}' ({kinds}): {problem}", "", ""

    tight_range = _a1_range_for_values(resolved_range, values)
    if not tight_range:
        logger.info(
            "[read_sheet_values] Skipping grid metadata fetch for range '%s': "
            "unable to determine tight bounds",
            resolved_range,
        )
        return unread(resolved_range, "the populated cells could not be located.")

    cell_count = _a1_range_cell_count(tight_range) or sum(len(row) for row in values)
    if cell_count > MAX_GRID_METADATA_CELLS:
        logger.info(
            "[read_sheet_values] Skipping grid metadata fetch for large range "
            "'%s' (%d cells > %d limit)",
            tight_range,
            cell_count,
            MAX_GRID_METADATA_CELLS,
        )
        return unread(
            tight_range, f"pass a range of at most {MAX_GRID_METADATA_CELLS} cells."
        )

    # Build a combined fields selector so we hit the API at most once.
    value_fields: list[str] = []
    if include_hyperlinks:
        value_fields.extend(["hyperlink", "textFormatRuns(format(link(uri)))"])
    if include_notes:
        value_fields.append("note")
    if include_smart_chips:
        value_fields.append("chipRuns")

    fields = (
        "sheets(properties(title),data(startRow,startColumn,"
        f"rowData(values({','.join(value_fields)}))))"
    )

    try:
        response = await asyncio.to_thread(
            service.spreadsheets()
            .get(
                spreadsheetId=spreadsheet_id,
                ranges=[tight_range],
                includeGridData=True,
                fields=fields,
            )
            .execute
        )
    except Exception as exc:
        logger.warning(
            "[read_sheet_values] Failed fetching grid metadata for range '%s': %s",
            tight_range,
            exc,
        )
        return unread(tight_range, "the request failed.")

    hyperlink_section = ""
    if include_hyperlinks:
        hyperlinks = _extract_cell_hyperlinks_from_grid(response)
        hyperlink_section = _format_sheet_hyperlink_section(
            hyperlinks=hyperlinks, range_label=tight_range
        )

    notes_section = ""
    if include_notes:
        notes = _extract_cell_notes_from_grid(response)
        notes_section = _format_sheet_notes_section(
            notes=notes, range_label=tight_range
        )

    smart_chips_section = ""
    if include_smart_chips:
        smart_chips = _extract_cell_smart_chips_from_grid(response)
        smart_chips_section = _format_sheet_smart_chips_section(
            smart_chips=smart_chips, range_label=tight_range
        )

    return hyperlink_section, notes_section, smart_chips_section


def _extract_cell_smart_chips_from_grid(spreadsheet: dict) -> list[dict[str, str]]:
    """
    Extract Drive and People smart chips from spreadsheet grid data.

    Returns a list of dictionaries with:
        - "cell": cell A1 reference
        - "type": "drive" | "person"
        - "value": Drive link URI or person email
    """
    smart_chips: list[dict[str, str]] = []
    for sheet in spreadsheet.get("sheets", []) or []:
        sheet_title = sheet.get("properties", {}).get("title") or "Unknown"
        for grid in sheet.get("data", []) or []:
            start_row = _coerce_int(grid.get("startRow"), default=0)
            start_col = _coerce_int(grid.get("startColumn"), default=0)
            for row_offset, row_data in enumerate(grid.get("rowData", []) or []):
                if not row_data:
                    continue
                for col_offset, cell_data in enumerate(
                    row_data.get("values", []) or []
                ):
                    if not cell_data:
                        continue
                    for chip_run in cell_data.get("chipRuns") or []:
                        # Reads also return plain-text runs, which carry an empty chip.
                        chip = chip_run.get("chip") or {}
                        if "richLinkProperties" in chip:
                            chip_type = "drive"
                            value = chip["richLinkProperties"].get("uri")
                        elif "personProperties" in chip:
                            chip_type = "person"
                            value = chip["personProperties"].get("email")
                        else:
                            continue
                        smart_chips.append(
                            {
                                "cell": _format_a1_cell(
                                    sheet_title,
                                    start_row + row_offset,
                                    start_col + col_offset,
                                ),
                                "type": chip_type,
                                "value": value or "",
                            }
                        )
    return smart_chips


def _format_sheet_smart_chips_section(
    *, smart_chips: list[dict[str, str]], range_label: str, max_details: int = 25
) -> str:
    """Format a list of smart chips into a human-readable section."""
    if not smart_chips:
        return ""

    labels = {"drive": "Drive Chip", "person": "Person Chip"}
    lines = [
        f"- {item['cell']}: [{labels[item['type']]}] {item['value']}"
        for item in smart_chips[:max_details]
    ]
    suffix = (
        f"\n... and {len(smart_chips) - max_details} more smart chips"
        if len(smart_chips) > max_details
        else ""
    )
    return f"\n\nSmart Chips in range '{range_label}':\n" + "\n".join(lines) + suffix


def _parse_single_chip_properties(
    item: Any, default_type: Optional[str] = None
) -> tuple[str, dict]:
    """Parse a single chip item (str or dict) into (chip_type, chip_properties)."""
    if item is None or item == "":
        raise UserInputError("Empty chip item cannot be parsed.")

    chip_type = default_type.lower() if default_type else None
    uri = None
    email = None

    if isinstance(item, dict):
        if "type" in item:
            chip_type = str(item["type"]).lower()
        uri = item.get("uri") or item.get("url")
        email = item.get("email")
        if not uri and not email:
            if "folder_id" in item:
                uri = f"https://drive.google.com/drive/folders/{item['folder_id']}"
                chip_type = "drive"
            elif "file_id" in item:
                uri = f"https://drive.google.com/file/d/{item['file_id']}/view"
                chip_type = "drive"
            elif "id" in item:
                uri = f"https://drive.google.com/open?id={item['id']}"
                chip_type = "drive"
    elif isinstance(item, str):
        val = item.strip()
        if not chip_type:
            if val.startswith(("http://", "https://")) or "drive.google.com" in val:
                chip_type = "drive"
                uri = val
            elif "@" in val and not val.startswith("http"):
                chip_type = "person"
                email = val.replace("mailto:", "").strip()
            elif len(val) >= 20 and re.match(r"^[A-Za-z0-9_-]+$", val):
                chip_type = "drive"
                uri = f"https://drive.google.com/open?id={val}"
            else:
                raise UserInputError(
                    f"Cannot infer chip type from '{val}'. Pass a Drive URL or ID, "
                    "an email address, or set chip_type explicitly."
                )
        elif chip_type == "drive":
            if val.startswith(("http://", "https://")):
                uri = val
            else:
                uri = f"https://drive.google.com/open?id={val}"
        elif chip_type == "person":
            email = val.replace("mailto:", "").strip()
    else:
        raise UserInputError(
            f"Unsupported chip item type: {type(item).__name__} ({item})"
        )

    if chip_type == "drive":
        if not uri:
            raise UserInputError(
                f"Drive chip requires a URI or file/folder ID, got: {item}"
            )
        return "drive", {"richLinkProperties": {"uri": uri}}
    elif chip_type == "person":
        if not email:
            raise UserInputError(f"Person chip requires an email address, got: {item}")
        return "person", {"personProperties": {"email": email}}
    else:
        raise UserInputError(
            f"Unknown chip_type '{chip_type}'. Supported types: 'drive', 'person'."
        )


def _create_chip_cell_data(
    item: Any, default_type: Optional[str] = None
) -> Optional[dict]:
    """Construct a CellData dictionary containing smart chip(s) for Sheets API.

    Args:
        item: A single chip (str or dict), or a list of chips for a single cell.
        default_type: Optional default chip type ("drive" or "person").

    Returns:
        A CellData dictionary with userEnteredValue and chipRuns, or None if item is empty.
    """
    if item is None or item == "" or item == []:
        return None

    # Multi-chips in a single cell: list or tuple of chip items
    if isinstance(item, (list, tuple)):
        active_items = [x for x in item if x is not None and x != ""]
        if not active_items:
            return None
        chip_runs = []
        for idx, sub_item in enumerate(active_items):
            _, chip_props = _parse_single_chip_properties(sub_item, default_type)
            chip_runs.append(
                {
                    "startIndex": idx * 2,
                    "chip": chip_props,
                }
            )
        return {
            "userEnteredValue": {"stringValue": " ".join(["@"] * len(active_items))},
            "chipRuns": chip_runs,
        }

    _, chip_props = _parse_single_chip_properties(item, default_type)
    return {
        "userEnteredValue": {"stringValue": "@"},
        "chipRuns": [
            {
                "startIndex": 0,
                "chip": chip_props,
            }
        ],
    }


def _normalize_chips_input(
    chips: Any,
    start_row: Optional[int],
    end_row: Optional[int],
    start_col: Optional[int],
    end_col: Optional[int],
    default_chip_type: Optional[str] = None,
) -> list[tuple[int, int, dict]]:
    """Parse input chips and map each chip to its (row_idx, col_idx, cell_data).

    Args:
        chips: Raw chips parameter (string, list, list of lists, dict).
        start_row: Zero-based start row index.
        end_row: Zero-based end row index (inclusive).
        start_col: Zero-based start column index.
        end_col: Zero-based end column index (inclusive).
        default_chip_type: Optional chip type override ("drive", "person").

    Returns:
        List of (row_idx, col_idx, cell_data) tuples.
    """
    if isinstance(chips, str):
        try:
            parsed = json.loads(chips)
            if isinstance(parsed, (list, dict, str)):
                chips = parsed
        except (json.JSONDecodeError, ValueError):
            pass

    start_r = start_row if start_row is not None else 0
    start_c = start_col if start_col is not None else 0

    updates: list[tuple[int, int, dict]] = []

    is_single_row = (
        start_row is not None and end_row is not None and start_row == end_row
    )
    is_single_col = (
        start_col is not None and end_col is not None and start_col == end_col
    )
    is_single_cell = is_single_row and is_single_col

    # Case 1: Single cell target (e.g. F3 or F3:F3)
    # Any chips provided (single item, list of chips, or nested list [[c1, c2]]) go into this single cell
    if is_single_cell:
        if isinstance(chips, list) and len(chips) == 1 and isinstance(chips[0], list):
            chips = chips[0]
        cell_data = _create_chip_cell_data(chips, default_chip_type)
        if cell_data is not None:
            updates.append((start_r, start_c, cell_data))
        return updates

    num_cols = (end_col - start_c + 1) if end_col is not None else None
    num_rows = (end_row - start_r + 1) if end_row is not None else None
    is_2d_grid = (num_cols is None or num_cols > 1) and (
        num_rows is None or num_rows > 1
    )

    # Case 2: 2D table grid (where chips is a list of rows)
    if (
        is_2d_grid
        and isinstance(chips, list)
        and len(chips) > 0
        and isinstance(chips[0], list)
    ):
        if end_row is not None and (start_r + len(chips) - 1) > end_row:
            raise UserInputError(
                f"2D chips row count ({len(chips)}) exceeds target range row bound ({num_rows} rows)."
            )
        for r_offset, row in enumerate(chips):
            r_idx = start_r + r_offset
            if end_col is not None and (start_c + len(row) - 1) > end_col:
                raise UserInputError(
                    f"2D chips column count ({len(row)}) exceeds target range column bound ({num_cols} cols)."
                )
            for c_offset, item in enumerate(row):
                c_idx = start_c + c_offset
                cell_data = _create_chip_cell_data(item, default_chip_type)
                if cell_data is not None:
                    updates.append((r_idx, c_idx, cell_data))
        return updates

    # Case 3: 1D list of items (each item can be a single chip or a list of chips for that cell)
    if isinstance(chips, list):
        if is_single_row and not is_single_col:
            # Horizontal fill (e.g. A1:C1)
            if end_col is not None and (start_c + len(chips) - 1) > end_col:
                raise UserInputError(
                    f"Number of chips ({len(chips)}) exceeds horizontal range capacity ({end_col - start_c + 1} cells)."
                )
            for c_offset, item in enumerate(chips):
                c_idx = start_c + c_offset
                cell_data = _create_chip_cell_data(item, default_chip_type)
                if cell_data is not None:
                    updates.append((start_r, c_idx, cell_data))
        elif is_single_col or (end_row is None and end_col is None):
            # Vertical fill (e.g. F3:F23 or F3:F)
            if end_row is not None and (start_r + len(chips) - 1) > end_row:
                raise UserInputError(
                    f"Number of chips ({len(chips)}) exceeds vertical range capacity ({end_row - start_r + 1} cells)."
                )
            for r_offset, item in enumerate(chips):
                r_idx = start_r + r_offset
                cell_data = _create_chip_cell_data(item, default_chip_type)
                if cell_data is not None:
                    updates.append((r_idx, start_c, cell_data))
        else:
            # 2D range in row-major order
            ncols = num_cols if num_cols is not None else 1
            nrows = num_rows if num_rows is not None else 1
            max_capacity = ncols * nrows
            if end_row is not None and len(chips) > max_capacity:
                raise UserInputError(
                    f"Number of chips ({len(chips)}) exceeds 2D range capacity ({max_capacity} cells)."
                )
            for i, item in enumerate(chips):
                r_idx = start_r + (i // ncols)
                c_idx = start_c + (i % ncols)
                cell_data = _create_chip_cell_data(item, default_chip_type)
                if cell_data is not None:
                    updates.append((r_idx, c_idx, cell_data))
        return updates

    # Case 4: Single item (string or dict) for a multi-cell range -> fill all cells in range
    single_cell_data = _create_chip_cell_data(chips, default_chip_type)
    if single_cell_data is None:
        return []

    if end_row is not None and end_col is not None:
        for r_idx in range(start_r, end_row + 1):
            for c_idx in range(start_c, end_col + 1):
                updates.append((r_idx, c_idx, single_cell_data))
    else:
        updates.append((start_r, start_c, single_cell_data))

    return updates


def _find_named_range(
    named_ranges: List[dict],
    target_id: Optional[str] = None,
    target_name: Optional[str] = None,
) -> Optional[dict]:
    """Find a named range in a list of named ranges by ID or name.

    Matches by target_id first if provided, then by target_name (exact match first,
    then case-insensitive match).
    """
    if target_id:
        target_id_str = str(target_id).strip()
        for nr in named_ranges:
            if nr.get("namedRangeId") == target_id_str:
                return nr

    if target_name:
        name_clean = target_name.strip()
        name_lower = name_clean.lower()
        # Exact match
        for nr in named_ranges:
            if nr.get("name") == name_clean:
                return nr
        # Case-insensitive match fallback
        for nr in named_ranges:
            if (nr.get("name") or "").strip().lower() == name_lower:
                return nr

    return None


def _format_named_ranges_list(
    named_ranges: List[dict],
    sheet_titles: dict[int, str],
    spreadsheet_id: str,
    user_google_email: str,
) -> str:
    """Format a list of named ranges into a human-readable markdown table."""
    if not named_ranges:
        return f"No named ranges found in spreadsheet '{spreadsheet_id}' for {user_google_email}."

    header = (
        f"Found {len(named_ranges)} named range(s) in spreadsheet '{spreadsheet_id}' for {user_google_email}:\n\n"
        "| Name | Range | Named Range ID |\n"
        "| :--- | :--- | :--- |\n"
    )
    rows = []
    for nr in named_ranges:
        nr_name = nr.get("name", "(unnamed)")
        nr_id = nr.get("namedRangeId", "(unknown)")
        grid_range = nr.get("range", {})
        a1_repr = _grid_range_to_a1(grid_range, sheet_titles)
        rows.append(f"| {nr_name} | {a1_repr} | {nr_id} |")

    return header + "\n".join(rows)


def _build_insert_comment_request(
    cell: str, sheets: List[dict], comment_content: str
) -> dict:
    """Build an insertComment request anchored to a single A1 cell."""
    grid_range = _parse_a1_range(cell, sheets)
    start_row = grid_range.get("startRowIndex")
    start_col = grid_range.get("startColumnIndex")
    is_single_cell = (
        start_row is not None
        and start_col is not None
        and grid_range.get("endRowIndex") == start_row + 1
        and grid_range.get("endColumnIndex") == start_col + 1
    )
    if not is_single_cell:
        raise UserInputError(
            f"cell must reference a single cell (e.g., 'Sheet1!B2'), got '{cell}'."
        )
    return {
        "insertComment": {
            "content": comment_content,
            "coordinate": {
                "sheetId": grid_range["sheetId"],
                "rowIndex": start_row,
                "columnIndex": start_col,
            },
        }
    }


async def _insert_cell_comment(
    sheets_service, spreadsheet_id: str, cell: str, comment_content: str
) -> str:
    """Create a comment anchored to a cell via the Sheets API; return its ID."""
    metadata = await asyncio.to_thread(
        sheets_service.spreadsheets()
        .get(spreadsheetId=spreadsheet_id, fields="sheets(properties(sheetId,title))")
        .execute
    )
    request = _build_insert_comment_request(
        cell, metadata.get("sheets", []), comment_content
    )

    response = await asyncio.to_thread(
        sheets_service.spreadsheets()
        .batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [request]})
        .execute
    )

    replies = response.get("replies") or [{}]
    thread = replies[0].get("insertComment", {}).get("commentThread", {})
    comment_id = thread.get("commentId")
    if not comment_id:
        raise RuntimeError(
            f"Sheets API did not return a comment ID for {cell}; check list_spreadsheet_comments before retrying."
        )
    return comment_id


async def _write_values(
    service: Any,
    spreadsheet_id: str,
    range_name: str,
    values: List[List[Any]],
    value_input_option: str,
    append: bool,
) -> dict[str, Any]:
    """Overwrite range_name with values, or append them after its data; return the update summary."""
    # NOTE: This increases response payload/shape by including `updatedData`, but lets
    # us detect Sheets error tokens (e.g. "#VALUE!", "#REF!") without an extra read.
    request = {
        "spreadsheetId": spreadsheet_id,
        "range": range_name,
        "valueInputOption": value_input_option,
        "includeValuesInResponse": True,
        "responseValueRenderOption": "FORMATTED_VALUE",
        "body": {"values": values},
    }
    values_api = service.spreadsheets().values()
    if not append:
        return await asyncio.to_thread(values_api.update(**request).execute)
    response = await asyncio.to_thread(
        values_api.append(insertDataOption="INSERT_ROWS", **request).execute
    )
    return response.get("updates", {})
