# Google Docs Tools Reference

MCP tools for reading, creating, editing, and managing Google Docs. All tools require `user_google_email` (string, required). The `document_id` parameter accepts a doc ID or a full Google Docs URL.

## Contents
- Reading & Search: get_doc_as_markdown, get_doc_content, search_docs, list_docs_in_folder
- Creating Documents: create_doc
- Text Editing: modify_doc_text, find_and_replace_doc
- Paragraph & List Styling: update_paragraph_style
- Structural Elements: insert_doc_elements, create_table_with_data, insert_doc_image
- Headers, Footers & Export: update_doc_headers_footers, export_doc_to_pdf
- Tabs: manage_doc_tab
- Comments: list_document_comments, manage_document_comment
- Inspection & Debugging: inspect_doc_structure, debug_table_structure
- Batch Operations: batch_update_doc
- Tips

---

## Reading & Search

### get_doc_as_markdown
Reads a Google Doc and returns it as Markdown, preserving headings, bold/italic/strikethrough, links, code spans, lists with nesting, and tables. Comments are included by default with anchor text context.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | Doc ID or full URL |
| include_comments | boolean | no | true | Include comments in output |
| comment_mode | string | no | inline | `inline` (footnote-style at anchor), `appendix` (grouped at bottom), or `none` |
| include_resolved | boolean | no | false | Include resolved comments |
| suggestions_view_mode | string | no | DEFAULT_FOR_CURRENT_ACCESS | `DEFAULT_FOR_CURRENT_ACCESS` (inline for editors), `SUGGESTIONS_INLINE` marks pending suggestions as `{++inserted++}` / `{--deleted--}` with a legend, and shows suggested text formatting as accepted; `PREVIEW_SUGGESTIONS_ACCEPTED` and `PREVIEW_WITHOUT_SUGGESTIONS` resolve them |
| tab_id | string | no | | Render only this tab (no child tabs); overrides a URL `?tab=`. Pass `""` to read every tab of such a URL |
| include_colors | boolean | no | false | Follow text with an explicit RGB foreground color with `[color: #rrggbb]`. Theme colors are not shown |
| heading | string | no | | Text of a body heading (case-insensitive, must match exactly one). Renders only that heading and its section, up to the next heading of equal or shallower level; comments are listed as document-wide |
| heading_level | integer | no | | 1-6; only match a heading of this level |

### get_doc_content
Retrieves plain text content of a Google Doc or a Drive file (.docx, etc.). Native Google Docs use the Docs API; Office files are downloaded and text-extracted via Drive API.

Set `preserve_context=True` to retain readable external-link destinations, internal heading/bookmark/tab targets, smart-chip values, table boundaries, headers, footers, footnotes, and object context exposed by the Docs API. This remains plain text. Its offsets must not be used as document editing indices. The default (`False`) retains the existing index-aligned output. With `tab_id`, context is limited to the selected tab. Office extraction is unaffected.

Comments, revision history, exact visual layout, and chip details hidden by the API are not included. Use `get_doc_as_markdown` for formatting or optional comments.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | Doc ID or file ID |
| suggestions_view_mode | string | no | DEFAULT_FOR_CURRENT_ACCESS | `DEFAULT_FOR_CURRENT_ACCESS`, `SUGGESTIONS_INLINE`, `PREVIEW_SUGGESTIONS_ACCEPTED`, or `PREVIEW_WITHOUT_SUGGESTIONS` |
| tab_id | string | no | | Select a specific Google Docs tab |
| preserve_context | boolean | no | false | Include readable semantic annotations; output offsets are no longer editing indices |
| heading | string | no | | Text of a body heading (case-insensitive, must match exactly one). Returns only that heading and its section, up to the next heading of equal or shallower level; the header reports the section's start index. Native Docs only |
| heading_level | integer | no | | 1-6; only match a heading of this level |

### search_docs
Searches for Google Docs by name using Drive API (mimeType filter).

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| query | string | yes | | Search query for doc names |
| page_size | integer | no | 10 | Max results to return |
| page_token | string | no | | `nextPageToken` from a previous response |
| corpora | string | no | | `user`, `domain`, `drive`, or `allDrives`; defaults to `drive` when drive_id is set, else `allDrives` |
| drive_id | string | no | | Shared drive ID to search |

### list_docs_in_folder
Lists Google Docs within a specific Drive folder.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| folder_id | string | no | root | Drive folder ID |
| page_size | integer | no | 100 | Max items to return |
| page_token | string | no | | `nextPageToken` from a previous response |

---

## Creating Documents

### create_doc
Creates a new Google Doc with optional initial content.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| title | string | yes | | Document title |
| content | string | no | (empty) | Initial text content |
| folder_id | string | no | root | Parent folder. Accepts a folder ID or shortcut; for shared drives, a folder inside that drive. If the move fails, the doc is still created in My Drive root and the reply reports why |

---

## Text Editing

### modify_doc_text
Insert or replace text and/or apply character formatting in a single operation. If `end_index` is not provided with text, text is inserted at `start_index`; provide both to replace a range. Formatting options can be applied with or without changing the text. Pass `heading` instead of `start_index` to edit the section under a heading without computing indices (see Heading mode below).

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| start_index | integer | no | | Docs API start position from `inspect_doc_structure`; `0` is also accepted as an alias for the first writable body position. Required unless `heading` is set |
| end_index | integer | no | | End position; omit to insert at start_index |
| text | string | no | | Text to insert or replace with. Rendered as Markdown when `heading` is set |
| heading | string | no | | Text of a body heading (case-insensitive, must match exactly one). Edits the section below it instead of an index range |
| heading_level | integer | no | | 1-6; only match a heading of this level |
| tab_id | string | no | | Target a specific tab; required with `heading` when the doc has multiple tabs |
| segment_id | string | no | | Header/footer/footnote segment ID from `inspect_doc_structure`; never guess. Prefer `update_doc_headers_footers` for plain header/footer text |
| end_of_segment | boolean | no | false | Insert `text` at the end of the body or segment instead of start_index. Not allowed with replacement or formatting. With `heading`, appends to the end of that section instead of replacing it |
| bold | boolean | no | | |
| italic | boolean | no | | |
| underline | boolean | no | | |
| strikethrough | boolean | no | | |
| font_size | number | no | | Size in points |
| font_family | string | no | | e.g. "Arial", "Times New Roman" |
| font_weight | integer | no | | 100-900 in steps of 100; requires font_family |
| text_color | string | no | | Hex color `#RRGGBB` |
| background_color | string | no | | Highlight color `#RRGGBB` |
| link_url | string | no | | Hyperlink URL (http/https) |
| write_mode | string | no | EDIT | `SUGGEST` records the change as a suggested edit |
| clear_link | boolean | no | | Remove hyperlinks from the range; cannot combine with link_url |
| baseline_offset | string | no | | `NONE`, `SUPERSCRIPT`, or `SUBSCRIPT` |
| small_caps | boolean | no | | |

### find_and_replace_doc
Find and replace text throughout a document (or a specific tab).

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| find_text | string | yes | | Text to search for |
| replace_text | string | yes | | Replacement text |
| match_case | boolean | no | false | Case-sensitive matching |
| tab_id | string | no | | Target a specific tab |
| write_mode | string | no | EDIT | `SUGGEST` records the replacements as suggested edits |

---

## Paragraph & List Styling

### update_paragraph_style
Apply paragraph-level formatting: heading styles (H1-H6), lists (bulleted/numbered with nesting), alignment, spacing, and indentation. All options can be combined in a single call.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| start_index | integer | yes | | Docs API start position from `inspect_doc_structure`; `0` is also accepted as an alias for the first writable body position |
| end_index | integer | yes | | Exclusive end; should cover the entire paragraph |
| tab_id | string | no | | Target a specific tab |
| segment_id | string | no | | Header/footer/footnote segment ID from `inspect_doc_structure` |
| heading_level | integer | no | | 0 = NORMAL_TEXT, 1-6 = H1-H6 |
| named_style_type | string | no | | `NORMAL_TEXT`, `TITLE`, `SUBTITLE`, `HEADING_1`-`HEADING_6`. Mutually exclusive with heading_level |
| alignment | string | no | | `START`, `CENTER`, `END`, `JUSTIFIED` |
| direction | string | no | | `LEFT_TO_RIGHT` or `RIGHT_TO_LEFT` |
| line_spacing | number | no | | Multiplier: 1.0 = single, 1.5, 2.0 = double |
| spacing_mode | string | no | | `NEVER_COLLAPSE` or `COLLAPSE_LISTS` |
| indent_first_line | number | no | | Points (36 = 0.5 inch) |
| indent_start | number | no | | Left indent in points |
| indent_end | number | no | | Right indent in points |
| space_above | number | no | | Points above paragraph |
| space_below | number | no | | Points below paragraph |
| keep_lines_together | boolean | no | | Keep all lines of the paragraph on one page |
| keep_with_next | boolean | no | | Keep on the same page as the next paragraph |
| avoid_widow_and_orphan | boolean | no | | |
| page_break_before | boolean | no | | Start the paragraph on a new page |
| shading_color | string | no | | Paragraph background `#RRGGBB` |
| border_edges | array | no | | Any of `top`, `bottom`, `left`, `right`, `between`; omit to update all four outer edges |
| border_color | string | no | black | `#RRGGBB` |
| border_width | number | no | 1 | Points; must be positive |
| border_padding | number | no | 4 | Points; non-negative |
| border_dash | string | no | SOLID | `SOLID`, `DOT`, or `DASH` |
| list_type | string | no | | `UNORDERED` (bullets), `ORDERED` (numbers), `CHECKBOX`, or `NONE` (remove list formatting; heading/named style changes do not clear it) |
| list_nesting_level | integer | no | 0 | Nesting depth 0-8; requires list_type other than `NONE` |
| bullet_preset | string | no | | Explicit Docs `BulletGlyphPreset`, e.g. `BULLET_DISC_CIRCLE_SQUARE`, `NUMBERED_DECIMAL_NESTED`; requires list_type other than `NONE` |

---

## Structural Elements

### insert_doc_elements
Insert a table, list, or page break.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| element_type | string | yes | | `table`, `list`, or `page_break` |
| index | integer | yes | | 0-based insertion position |
| rows | integer | no | | Required for `table` |
| columns | integer | no | | Required for `table` |
| list_type | string | no | | Required for `list`: `UNORDERED` or `ORDERED` |
| text | string | no | | Initial text content for list items |

### create_table_with_data
Creates a table pre-populated with data in one operation. Always call `inspect_doc_structure` first to get a safe insertion index (use the `total_length` value).

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| table_data | array | yes | | 2D list of strings: `[["H1","H2"],["r1c1","r1c2"]]`. All rows must have the same column count. Use `""` for empty cells, never null |
| index | integer | yes | | Get from `inspect_doc_structure` `total_length` |
| bold_headers | boolean | no | true | Bold the first row |
| header_rows | integer | no | 0 | Leading rows to repeat after each page break; 0 to row count |
| tab_id | string | no | | Target a specific tab |

### insert_doc_image
Insert an image from Drive or a public URL.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| image_source | string | yes | | Drive file ID or public image URL |
| index | integer | yes | | 0-based insertion position |
| width | integer | no | 0 | Image width in points (0 = auto) |
| height | integer | no | 0 | Image height in points (0 = auto) |

---

## Headers, Footers & Export

### update_doc_headers_footers
Set or update header/footer content.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| section_type | string | yes | | `header` or `footer` |
| content | string | yes | | Text content |
| header_footer_type | string | no | DEFAULT | `DEFAULT`, `FIRST_PAGE_ONLY`, or `EVEN_PAGE` |

### export_doc_to_pdf
Export a Google Doc or Google Sheet to PDF and save it to Drive: the whole file, one Doc tab, or one sheet with page setup.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | Google Doc or Google Sheet ID |
| pdf_filename | string | no | (original name + "_PDF", or "name - tab/sheet") | PDF file name |
| folder_id | string | no | (root) | Destination folder ID |
| tab_id | string | no | | Docs only: export one tab; IDs from `inspect_doc_structure` |
| sheet_name | string | no | | Sheets only: export one sheet by name |
| gid | integer | no | | Sheets only: export one sheet by ID, instead of `sheet_name` |
| page_setup | object | no | (Google defaults) | Sheets only: `size`, `portrait`, `fit` (`width`/`height`/`page`/`none`), `gridlines`, `sheet_names`, `print_title`, `page_numbers`, `range` (A1), `margins` (inches: `top`/`bottom`/`left`/`right`), `repeat_frozen_rows` |

Tab, sheet and page-setup exports use Google's undocumented `docs.google.com` export URLs; a response that is not a PDF is reported as an error.

---

## Tabs

### manage_doc_tab
Create, rename, delete, or populate tabs from Markdown. Uses `action` to select the operation.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| action | string | yes | | `"create"`, `"rename"`, `"delete"`, or `"populate_from_markdown"` |
| tab_id | string | rename/delete/populate | | Get from `inspect_doc_structure` |
| title | string | create/rename | | Tab title |
| index | integer | create | | 0-based position among sibling tabs |
| parent_tab_id | string | no | | Nest under a parent tab (create only) |
| markdown_text | string | populate | | Markdown source to render |
| replace_existing | boolean | no | `true` | Clear tab body before inserting markdown |

**Supported markdown** (populate_from_markdown action)

Headings (H1-H6), paragraphs, bold/italic/code inline, links, ordered
and unordered lists, fenced code blocks, blockquotes, horizontal rules,
GFM pipe tables (native Docs tables with a bold header row), and images
rendered as linked alt text fallback.

Not yet supported: embedded image insertion (images rendered as linked alt text fallback only), tables inside blockquotes or lists, or over 20 columns or 1000 rows (plain-text rows), footnotes, smart chips, equations.

**Example**

~~~python
# Create a tab, then populate it from markdown
manage_doc_tab(document_id="...", action="create", title="Blog Article", index=0)
manage_doc_tab(
    document_id="...",
    action="populate_from_markdown",
    tab_id="t.0.5",
    markdown_text=open("blog.md").read(),
)
~~~

---

## Comments

### list_document_comments
List all comments on a document.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| max_comments | integer | no | 100 | Cap on comments returned; must be at least 1. Default comes from `WORKSPACE_MCP_COMMENTS_MAX`; unset, invalid, or non-positive values fall back to 100 |

### manage_document_comment
Create, reply to, resolve, edit, or delete a comment. A comment created with `anchor_text` is tied to that text and shows in the margin next to it, like one made in the editor; without it the comment is document-level.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| action | string | yes | | `create`, `reply`, `resolve`, `update`, or `delete` |
| comment_content | string | no | | Required for `create`, `reply`, and `update`; anchored comments are capped at 2048 UTF-8 bytes |
| comment_id | string | no | | Required for `reply`, `resolve`, `update`, and `delete` |
| anchor_text | string | no | | `create` only. Nonblank literal text within one paragraph, occurring exactly once in the tab (table cells included); the comment anchors to it |
| tab_id | string | no | | `create` only, with `anchor_text`. Tab to search; the first tab by default |

Tip: pick an anchor contained in one paragraph and unique across the tab. An anchor that matches several places, or none, is refused before anything is written. Omit `anchor_text` for a document-level comment; a whitespace-only anchor is rejected.

---

## Inspection & Debugging

### inspect_doc_structure
Returns document structure metadata: element count, total length, table positions and dimensions, and available tabs. Essential before any index-based operation.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| detailed | boolean | no | false | Return detailed structure info |
| tab_id | string | no | | Inspect a specific tab (default: main document) |
| preview_chars | integer | no | 100 | Max characters of paragraph/header/footer text previews; `0` or null for full text (needed to locate a token inside a long paragraph) |
| find_text | string | no | | Locate literal text in the inspected tab's body (table cells included); adds `text_matches` |

Key output fields:
- `text_matches` -- with `find_text`: `count`, and up to 50 `matches` each with `start_index`, `end_index`, `context`; `truncated` when more were found
- `total_elements` -- number of document elements
- `total_length` -- maximum safe insertion index
- `tables` -- count of existing tables
- `table_details` -- position and dimensions per table
- `tabs` -- list of tabs with IDs (when no tab_id specified)
- `empty_paragraphs` -- newline-only body paragraph count, excluding existing or suggested object anchors
- `empty_paragraph_ranges` / `empty_paragraph_ranges_truncated` -- first 100 start/end extents and whether more exist
- `last_paragraph` -- `is_list_item` and `is_empty`, or null if no body paragraphs

Matches retain paragraph-ending newlines. Before using a match with `delete_text`, exclude protected final newlines in bodies and table cells. A newline before a table, table of contents or section break can only be deleted together with that structural element.

Paragraph statistics exclude nested paragraphs and appear at the top level in basic
mode, under `statistics` in detailed mode. Before cleanup, use `detailed=true` to
check adjacent elements, formatting, and object anchors. Preserve the final newline
(`end == total_length`, possibly omitted by truncation) and newlines before tables,
tables of contents, or section breaks. Required empty paragraphs are still counted.

### debug_table_structure
Detailed view of a single table's layout: dimensions, cell positions, current content, and insertion indices per cell. Use after creating or populating a table to verify results.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| table_index | integer | no | 0 | 0-based table number (0 = first table) |
| tab_id | string | no | | Tab containing the table (default: first tab) |

---

## Batch Operations

### batch_update_doc
Execute multiple operations atomically in a single API call. Each operation is a dict with a `type` field. All operations accept an optional `tab_id`.

| Parameter | Type | Required | Default | Notes |
|-----------|------|----------|---------|-------|
| user_google_email | string | yes | | |
| document_id | string | yes | | |
| operations | array | yes | | List of operation dicts (see types below) |
| write_mode | string | no | EDIT | `SUGGEST` records the operations as suggested edits. The Docs API rejects some operations as suggestions, such as tab and named range changes, and then applies none of the batch |

**Operation types:**

| Type | Required fields | Optional fields |
|------|----------------|-----------------|
| `insert_text` | `index`, `text` | |
| `delete_text` | `start_index`, `end_index` | |
| `replace_text` | `start_index`, `end_index`, `text` | |
| `format_text` | `start_index`, `end_index` | `bold`, `italic`, `underline`, `strikethrough`, `font_size`, `font_family`, `text_color`, `background_color`, `link_url` |
| `update_paragraph_style` | `start_index`, `end_index` | `heading_level` (0-6), `alignment`, `line_spacing`, `indent_first_line`, `indent_start`, `indent_end`, `space_above`, `space_below` |
| `insert_table` | `index`, `rows`, `columns` | |
| `insert_page_break` | `index` | |
| `insert_person` | `email`, plus one of `index`, `end_of_segment=true`, `after_heading`, `before_heading` or `anchor_text` | `anchor_position`, `segment_id` (inserts an @mention smart chip) |
| `insert_date` | `date` (`YYYY-MM-DD` or ISO 8601 with a time zone), plus one of `index`, `end_of_segment=true`, `after_heading`, `before_heading` or `anchor_text` | `anchor_position`, `segment_id`, `date_format`, `time_format`, `timezone` (needs `time_format=TIME_FORMAT_HOUR_MINUTE_TIMEZONE`; inserts a date smart chip) |
| `create_dropdown_definition` | `title`, `options` (2-50 choices) | `dropdown_definition_id`; each choice has `display_value` and optional `option_id`, `text_color`, `background_color` (`#RRGGBB`) |
| `insert_dropdown` | `dropdown_definition_id`, plus one of `index`, `end_of_segment=true`, `after_heading`, `before_heading`, `anchor_text` | `selected_option_id` (defaults to first choice), `segment_id`, `anchor_position` |
| `find_replace` | `find_text`, `replace_text` | `match_case` |
| `create_bullet_list` | `start_index`, `end_index` | `list_type` (`UNORDERED`/`ORDERED`/`NONE`), `nesting_level` (0-8), `paragraph_start_indices` |
| `insert_doc_tab` | `title`, `index` | `parent_tab_id` |
| `delete_doc_tab` | `tab_id` | |
| `update_doc_tab` | `tab_id`, `title` | |

Use `list_type='NONE'` in `create_bullet_list` to remove existing list formatting.

### Native status dropdowns

A definition belongs to one tab (the first tab when `tab_id` is omitted) and is
reused by every chip in that tab. Definitions are not shared across tabs or
documents. `title` and each `display_value` take 1-200 characters. Invalid
operations are rejected before anything is written.

```json
[
  {
    "type": "create_dropdown_definition",
    "dropdown_definition_id": "kix.meeting_status",
    "title": "Meeting status",
    "options": [
      {"option_id": "dropdownItem.todo", "display_value": "To do", "background_color": "#E8EAED", "text_color": "#3C4043"},
      {"option_id": "dropdownItem.active", "display_value": "In progress", "background_color": "#FEEFC3", "text_color": "#594300"},
      {"option_id": "dropdownItem.done", "display_value": "Done", "background_color": "#CEEAD6", "text_color": "#0D652D"}
    ]
  },
  {
    "type": "insert_dropdown",
    "dropdown_definition_id": "kix.meeting_status",
    "selected_option_id": "dropdownItem.todo",
    "end_of_segment": true
  }
]
```

A definition ID must match `^kix\.[a-zA-Z0-9_-]{2,14}$` and be unique within its
tab; an option ID must match `^dropdownItem\.[a-zA-Z0-9_-]{2,14}$` and be unique
within its definition. Explicit IDs let one batch create a definition and insert
its chips. Omit them and Google generates them: the `Dropdown results` JSON in
the response lists each created definition (`title`, `dropdown_definition_id`,
`tab_id`, `options` with `option_id` and `display_value`) and each inserted chip
(`dropdown_id`, `dropdown_definition_id`, `selected_option_id`, `tab_id`), where
a `null` `tab_id` means the first tab. Do not repeat a successful creation with
the same IDs.

For an existing definition, submit only `insert_dropdown`. Anchored insertions
(`after_heading`, `before_heading`, `anchor_text`) cannot share a batch with other
operation types, so create the definition first. Updating or deleting definitions
and changing an existing chip's selection are not supported.

---

## Tips

**Index-based editing**: Google Docs uses a flat character index. Index 0 is reserved for the leading section break, so `inspect_doc_structure` reports body content starting at index 1. Use those raw Docs API indices for edits and formatting. For convenience, `modify_doc_text` and `update_paragraph_style` also accept `start_index=0` when you mean "the first writable body position." After any edit that adds or removes content, indices shift -- re-inspect before the next operation, or work from the end of the document backward.

**Batch operations and index ordering**: When using `batch_update_doc` with multiple operations that change document length (inserts, deletes), process them from highest index to lowest. This prevents earlier operations from invalidating the indices of later ones. Alternatively, use `find_replace` operations which do not depend on indices.

**Structural inspection workflow**: For tables: (1) call `inspect_doc_structure` to get `total_length`, (2) use that as the insertion index for `create_table_with_data`, (3) call `debug_table_structure` to verify the result. Never guess insertion indices.

**Suggesting instead of editing**: Pass `write_mode="SUGGEST"` to `modify_doc_text`, `find_and_replace_doc`, or `batch_update_doc` to record changes as suggested edits that collaborators accept or reject in Docs. The Docs API rejects some requests as suggestions, such as named range and tab changes. To check what pending suggestions would change, compare `get_doc_content` output with `suggestions_view_mode` set to `PREVIEW_SUGGESTIONS_ACCEPTED` and to `PREVIEW_WITHOUT_SUGGESTIONS`; the plain text does not mark which text is suggested, and `SUGGESTIONS_INLINE` runs old and new text together.

**Formatting without changing text**: Call `modify_doc_text` with `start_index` and `end_index` but omit `text` to apply formatting (bold, italic, color, etc.) to existing content.

**Heading mode**: `modify_doc_text` with `heading="Status"` (optionally `heading_level`) resolves the section under that heading in one call: from the end of the heading paragraph to the next heading of equal or shallower level (or the end of the body). The heading itself is kept. `text` is rendered as Markdown and replaces the section's content; add `end_of_segment=true` to append to the section instead; formatting parameters without `text` apply to the whole section. A heading that matches more than once is refused; narrow it with `heading_level` or edit by index. Only body headings are addressable (not headings inside tables, footnotes, headers or footers); a multi-tab doc needs `tab_id`. Sections containing footnote references can be appended to but not replaced.

**Choose the reader by output**: `get_doc_as_markdown` preserves formatting and can include comments. `get_doc_content` defaults to index-aligned text for editing; set `preserve_context=True` for readable link/chip targets and document segments. It also supports non-Google-Docs files.

**Tab operations**: Use `inspect_doc_structure` (without `tab_id`) to discover available tabs and their IDs. Then pass `tab_id` to editing tools or to `inspect_doc_structure` again to get structure within a specific tab.

**Comments**: `get_doc_as_markdown` with `comment_mode: "inline"` gives the most useful view of comments in context. Use `list_document_comments` for structured comment data, and `manage_document_comment` to create (anchored to text with `anchor_text`, or document-level), reply, resolve, edit, or delete.
