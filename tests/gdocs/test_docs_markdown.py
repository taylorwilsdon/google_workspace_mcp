"""Tests for the Google Docs to Markdown converter."""

import sys
import os
from typing import Any

import pytest
from markdown_it import MarkdownIt

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from gdocs.docs_markdown import (
    convert_doc_to_markdown,
    format_comments_appendix,
    format_comments_inline,
    parse_checklist_states,
    parse_drive_comments,
)


# --- Fixtures ---

SIMPLE_DOC = {
    "title": "Simple Test",
    "body": {
        "content": [
            {"sectionBreak": {"sectionStyle": {}}},
            {
                "paragraph": {
                    "elements": [
                        {"textRun": {"content": "Hello world\n", "textStyle": {}}}
                    ],
                    "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                }
            },
            {
                "paragraph": {
                    "elements": [
                        {"textRun": {"content": "This is ", "textStyle": {}}},
                        {"textRun": {"content": "bold", "textStyle": {"bold": True}}},
                        {"textRun": {"content": " and ", "textStyle": {}}},
                        {
                            "textRun": {
                                "content": "italic",
                                "textStyle": {"italic": True},
                            }
                        },
                        {"textRun": {"content": " text.\n", "textStyle": {}}},
                    ],
                    "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                }
            },
        ]
    },
}

HEADINGS_DOC = {
    "title": "Headings",
    "body": {
        "content": [
            {"sectionBreak": {"sectionStyle": {}}},
            {
                "paragraph": {
                    "elements": [{"textRun": {"content": "Title\n", "textStyle": {}}}],
                    "paragraphStyle": {"namedStyleType": "TITLE"},
                }
            },
            {
                "paragraph": {
                    "elements": [
                        {"textRun": {"content": "Heading one\n", "textStyle": {}}}
                    ],
                    "paragraphStyle": {"namedStyleType": "HEADING_1"},
                }
            },
            {
                "paragraph": {
                    "elements": [
                        {"textRun": {"content": "Heading two\n", "textStyle": {}}}
                    ],
                    "paragraphStyle": {"namedStyleType": "HEADING_2"},
                }
            },
        ]
    },
}

TABLE_DOC = {
    "title": "Table Test",
    "body": {
        "content": [
            {"sectionBreak": {"sectionStyle": {}}},
            {
                "table": {
                    "rows": 2,
                    "columns": 2,
                    "tableRows": [
                        {
                            "tableCells": [
                                {
                                    "content": [
                                        {
                                            "paragraph": {
                                                "elements": [
                                                    {
                                                        "textRun": {
                                                            "content": "Name\n",
                                                            "textStyle": {},
                                                        }
                                                    }
                                                ],
                                                "paragraphStyle": {
                                                    "namedStyleType": "NORMAL_TEXT"
                                                },
                                            }
                                        }
                                    ]
                                },
                                {
                                    "content": [
                                        {
                                            "paragraph": {
                                                "elements": [
                                                    {
                                                        "textRun": {
                                                            "content": "Age\n",
                                                            "textStyle": {},
                                                        }
                                                    }
                                                ],
                                                "paragraphStyle": {
                                                    "namedStyleType": "NORMAL_TEXT"
                                                },
                                            }
                                        }
                                    ]
                                },
                            ]
                        },
                        {
                            "tableCells": [
                                {
                                    "content": [
                                        {
                                            "paragraph": {
                                                "elements": [
                                                    {
                                                        "textRun": {
                                                            "content": "Alice\n",
                                                            "textStyle": {},
                                                        }
                                                    }
                                                ],
                                                "paragraphStyle": {
                                                    "namedStyleType": "NORMAL_TEXT"
                                                },
                                            }
                                        }
                                    ]
                                },
                                {
                                    "content": [
                                        {
                                            "paragraph": {
                                                "elements": [
                                                    {
                                                        "textRun": {
                                                            "content": "30\n",
                                                            "textStyle": {},
                                                        }
                                                    }
                                                ],
                                                "paragraphStyle": {
                                                    "namedStyleType": "NORMAL_TEXT"
                                                },
                                            }
                                        }
                                    ]
                                },
                            ]
                        },
                    ],
                }
            },
        ]
    },
}

LIST_DOC = {
    "title": "List Test",
    "lists": {
        "kix.list001": {
            "listProperties": {
                "nestingLevels": [
                    {"glyphType": "GLYPH_TYPE_UNSPECIFIED", "glyphSymbol": "\u2022"},
                ]
            }
        }
    },
    "body": {
        "content": [
            {"sectionBreak": {"sectionStyle": {}}},
            {
                "paragraph": {
                    "elements": [
                        {"textRun": {"content": "Item one\n", "textStyle": {}}}
                    ],
                    "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                    "bullet": {"listId": "kix.list001", "nestingLevel": 0},
                }
            },
            {
                "paragraph": {
                    "elements": [
                        {"textRun": {"content": "Item two\n", "textStyle": {}}}
                    ],
                    "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                    "bullet": {"listId": "kix.list001", "nestingLevel": 0},
                }
            },
        ]
    },
}


# --- Converter tests ---


class TestTextFormatting:
    def test_plain_text(self):
        md = convert_doc_to_markdown(SIMPLE_DOC)
        assert "Hello world" in md

    def test_bold(self):
        md = convert_doc_to_markdown(SIMPLE_DOC)
        assert "**bold**" in md

    def test_italic(self):
        md = convert_doc_to_markdown(SIMPLE_DOC)
        assert "*italic*" in md


def _soft_break_doc(
    runs: list[tuple[str, dict[str, Any]]], **paragraph: Any
) -> dict[str, Any]:
    """Build a doc with one paragraph from (text, text style) pairs."""
    elements = [{"textRun": {"content": t, "textStyle": s}} for t, s in runs]
    return {"body": {"content": [{"paragraph": {"elements": elements, **paragraph}}]}}


class TestSoftLineBreaks:
    """Shift+Enter in Google Docs, which the API returns as a vertical tab."""

    BOLD = {"bold": True}
    MONO = {"weightedFontFamily": {"fontFamily": "Courier New"}}

    def test_paragraph(self) -> None:
        doc = _soft_break_doc([("1 Main St\vSpringfield\n", {})])
        md = convert_doc_to_markdown(doc)
        assert md == "1 Main St  \nSpringfield\n"
        assert "1 Main St<br />\nSpringfield" in MarkdownIt().render(md)

    @pytest.mark.parametrize(
        "runs, expected",
        [
            ([("one\vtwo\n", BOLD)], "**one**  \n**two**\n"),
            ([("Name: \v", BOLD), ("Ann\n", {})], "**Name:**  \nAnn\n"),
            ([("one", {}), ("\vtwo\n", BOLD)], "one  \n**two**\n"),
            ([("if x:\v  f()\n", MONO)], "`if x:`  \n`  f()`\n"),
            ([("x  \vy\n", MONO)], "`x  `  \n`y`\n"),
            ([("one  \v  two\n", BOLD)], "**one**  \n**two**\n"),
            ([("one\v\n", BOLD)], "**one**\n"),
        ],
    )
    def test_styled_text(
        self, runs: list[tuple[str, dict[str, Any]]], expected: str
    ) -> None:
        assert convert_doc_to_markdown(_soft_break_doc(runs)) == expected

    def test_link(self) -> None:
        link = {"link": {"url": "https://example.com"}}
        md = convert_doc_to_markdown(_soft_break_doc([("one\vtwo\n", link)]))
        assert md == "[one  \ntwo](https://example.com)\n"

    def test_heading_stays_on_one_line(self) -> None:
        style = {"namedStyleType": "HEADING_2"}
        doc = _soft_break_doc([("Report\vDraft\n", {})], paragraphStyle=style)
        assert convert_doc_to_markdown(doc) == "## Report Draft\n"

    def test_list_item_continues_at_its_content_column(self) -> None:
        doc = _numbered_list_doc([("First\v- note", 0), ("Detail\v\vmore", 1)])
        md = convert_doc_to_markdown(doc)
        assert md == "1. First  \n   \\- note\n   1. Detail  \n      \\\n      more\n"
        html = MarkdownIt().render(md)
        assert "First<br />\n- note" in html
        assert "Detail<br />\n<br />\nmore" in html

    def test_consecutive_breaks_stay_in_the_paragraph(self) -> None:
        link = {"link": {"url": "https://example.com"}}
        md = convert_doc_to_markdown(_soft_break_doc([("one\v\vtwo\n", link)]))
        assert md == "[one  \n\\\ntwo](https://example.com)\n"
        assert "one<br />\n<br />\ntwo</a>" in MarkdownIt().render(md)

    @pytest.mark.parametrize(
        "line",
        ["# a", "- a", "+ a", "* a", "-", "1. a", "1) a", "> a", "---", "===", "***"]
        + [
            "* * *",
            "-- -",
            "___",
            "```",
            "````",
            "~~~ a",
            "2. a",
            "#a",
            "-a",
            "1.5",
            "a # b",
        ],
    )
    def test_next_line_does_not_start_a_block(self, line: str) -> None:
        md = convert_doc_to_markdown(_soft_break_doc([(f"one\v{line}\n", {})]))
        tokens = MarkdownIt("gfm-like", {"linkify": False}).parse(md)
        assert [token.type for token in tokens] == [
            "paragraph_open",
            "inline",
            "paragraph_close",
        ]
        text = [child.content for child in tokens[1].children if child.content]
        assert "".join(text) == f"one{line}"

    def test_table_cell_stays_on_one_line(self) -> None:
        cells = [
            {"content": _soft_break_doc([(text, {})])["body"]["content"]}
            for text in ("one\vtwo\n", "three\n")
        ]
        doc = {"body": {"content": [{"table": {"tableRows": [{"tableCells": cells}]}}]}}
        assert "| one two | three |" in convert_doc_to_markdown(doc)


class TestTextColors:
    """include_colors is opt-in and defaults to False (no behavior change)."""

    COLORED_DOC = {
        "title": "Colored Test",
        "body": {
            "content": [
                {"sectionBreak": {"sectionStyle": {}}},
                {
                    "paragraph": {
                        "elements": [
                            {"textRun": {"content": "Plain, ", "textStyle": {}}},
                            {
                                "textRun": {
                                    "content": "purple",
                                    "textStyle": {
                                        "bold": True,
                                        "foregroundColor": {
                                            "color": {
                                                "rgbColor": {
                                                    "red": 0.45098039,
                                                    "green": 0.25098039,
                                                    "blue": 0.54901961,
                                                }
                                            }
                                        },
                                    },
                                }
                            },
                            {"textRun": {"content": " text.\n", "textStyle": {}}},
                        ],
                        "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                    }
                },
            ]
        },
    }

    THEME_COLOR_DOC = {
        "title": "Theme Colored Test",
        "body": {
            "content": [
                {
                    "paragraph": {
                        "elements": [
                            {
                                "textRun": {
                                    "content": "Themed\n",
                                    "textStyle": {
                                        "foregroundColor": {
                                            "color": {"themeColor": "TEXT1"}
                                        }
                                    },
                                }
                            }
                        ],
                        "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                    }
                }
            ]
        },
    }

    def test_color_omitted_by_default(self):
        """Without include_colors, output is unchanged for existing callers."""
        md = convert_doc_to_markdown(self.COLORED_DOC)
        assert md == "Plain, **purple** text.\n"
        assert "[color:" not in md

    def test_color_annotated_when_opted_in(self):
        md = convert_doc_to_markdown(self.COLORED_DOC, include_colors=True)
        assert md == "Plain, **purple** [color: #73408c] text.\n"

    def test_theme_color_not_annotated(self):
        """A theme color has no fixed hex value, so it is left unannotated."""
        md = convert_doc_to_markdown(self.THEME_COLOR_DOC, include_colors=True)
        assert "[color:" not in md
        assert "Themed" in md

    RED = {"foregroundColor": {"color": {"rgbColor": {"red": 1.0}}}}
    BLUE = {"foregroundColor": {"color": {"rgbColor": {"blue": 1.0}}}}
    LINK = {"link": {"url": "https://example.com"}}

    @pytest.mark.parametrize(
        "runs, expected",
        [
            (
                [("Hel", {**RED, "bold": True}), ("lo", RED), (" there\n", {})],
                "**Hel**lo [color: #ff0000] there\n",
            ),
            ([("Hello", {}), (" ", RED), ("world\n", {})], "Hello world\n"),
            ([("Owner ", RED), ("next\n", {})], "Owner [color: #ff0000] next\n"),
            (
                [("see ", {}), ("docs", {**RED, **LINK}), ("\n", {})],
                "see [docs](https://example.com) [color: #ff0000]\n",
            ),
            (
                [("re", {**RED, **LINK}), ("ad", {**BLUE, **LINK}), ("\n", {})],
                "[re](https://example.com) [color: #ff0000]"
                "[ad](https://example.com) [color: #0000ff]\n",
            ),
        ],
    )
    def test_color_annotated_once_per_visible_run_group(self, runs, expected):
        elements = [
            {"textRun": {"content": content, "textStyle": style}}
            for content, style in runs
        ]
        doc = {"body": {"content": [{"paragraph": {"elements": elements}}]}}
        assert convert_doc_to_markdown(doc, include_colors=True) == expected


class TestTextLinks:
    @pytest.mark.parametrize(
        "url, expected_href",
        [
            ("https://example.com/api", "https://example.com/api"),
            ("https://example.com/a)b", "https://example.com/a)b"),
            ("https://example.com/a(b", "https://example.com/a(b"),
            ("https://example.com/a(b)c", "https://example.com/a(b)c"),
            ("https://example.com/a b", "https://example.com/a%20b"),
            ("https://example.com/a\tb", "https://example.com/a%09b"),
            ("https://example.com/a\nb", "https://example.com/a%0Ab"),
            ("https://example.com/<a>)", "https://example.com/%3Ca%3E)"),
            ("https://example.com/a\\)b", "https://example.com/a%5C)b"),
        ],
    )
    @pytest.mark.parametrize("monospace", [False, True])
    def test_url_destinations_round_trip_through_markdown(
        self, url, expected_href, monospace
    ):
        """URL punctuation and whitespace cannot truncate or break rendered links."""
        style = {"link": {"url": url}}
        if monospace:
            style["weightedFontFamily"] = {"fontFamily": "Roboto Mono"}
        doc = {
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": "Reference\n",
                                        "textStyle": style,
                                    }
                                }
                            ]
                        }
                    }
                ]
            }
        }

        markdown = convert_doc_to_markdown(doc)
        tokens = MarkdownIt().parseInline(markdown.strip())[0].children
        assert [
            token.attrGet("href") for token in tokens if token.type == "link_open"
        ] == [expected_href]
        assert "".join(token.content for token in tokens) == "Reference"
        if url == "https://example.com/api":
            label = "`Reference`" if monospace else "Reference"
            assert markdown == f"[{label}]({url})\n"

    @pytest.mark.parametrize(
        "content",
        [
            "example()",
            "a`b",
            "a``b`c",
            "`start",
            "end`",
            "`both`",
            "```",
            "a```b``c",
            " `padded` ",
            " padded ",
            "   ",
        ],
    )
    @pytest.mark.parametrize("linked", [False, True])
    def test_monospace_content_round_trips_through_markdown(self, content, linked):
        """Backticks and edge spaces survive parsing, including inside styled links."""
        style = {"weightedFontFamily": {"fontFamily": "Roboto Mono"}}
        if linked:
            style.update({"bold": True, "link": {"url": "https://example.com/api"}})
        doc = {
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {"textRun": {"content": "Before "}},
                                {"textRun": {"content": content, "textStyle": style}},
                                {"textRun": {"content": " after\n"}},
                            ]
                        }
                    }
                ]
            }
        }

        markdown = convert_doc_to_markdown(doc)
        tokens = MarkdownIt().parseInline(markdown.strip())[0].children
        code = [token for token in tokens if token.type == "code_inline"]
        assert len(code) == 1
        assert code[0].content == content
        assert "".join(token.content for token in tokens) == f"Before {content} after"
        if linked:
            assert [
                token.attrGet("href") for token in tokens if token.type == "link_open"
            ] == ["https://example.com/api"]
            assert any(token.type == "strong_open" for token in tokens)

    def test_external_and_internal_link_targets(self):
        """Markdown retains styled URLs and readable heading, bookmark, and tab IDs."""
        doc = {
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": "External",
                                        "textStyle": {
                                            "italic": True,
                                            "link": {"url": "https://example.com"},
                                        },
                                    }
                                },
                                {"textRun": {"content": " ", "textStyle": {}}},
                                {
                                    "textRun": {
                                        "content": "Heading",
                                        "textStyle": {
                                            "link": {
                                                "heading": {
                                                    "id": "heading-1",
                                                    "tabId": "tab-2",
                                                }
                                            }
                                        },
                                    }
                                },
                                {"textRun": {"content": " ", "textStyle": {}}},
                                {
                                    "textRun": {
                                        "content": "Bookmark",
                                        "textStyle": {
                                            "link": {
                                                "bookmarkId": "bookmark-1",
                                                "tabId": "tab-3",
                                            }
                                        },
                                    }
                                },
                                {"textRun": {"content": " ", "textStyle": {}}},
                                {
                                    "textRun": {
                                        "content": "Tab\n",
                                        "textStyle": {"link": {"tabId": "tab-4"}},
                                    }
                                },
                            ]
                        }
                    }
                ]
            }
        }

        assert convert_doc_to_markdown(doc) == (
            "[*External*](https://example.com) "
            "Heading [heading: heading-1, tab: tab-2] "
            "Bookmark [bookmark: bookmark-1, tab: tab-3] "
            "Tab [tab: tab-4]\n"
        )

    def test_monospace_link_keeps_code_span_and_destination(self):
        """A monospace link retains both its code formatting and destination."""
        doc = {
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": "example()\n",
                                        "textStyle": {
                                            "weightedFontFamily": {
                                                "fontFamily": "Roboto Mono"
                                            },
                                            "link": {"url": "https://example.com/api"},
                                        },
                                    }
                                }
                            ]
                        }
                    }
                ]
            }
        }

        assert convert_doc_to_markdown(doc) == (
            "[`example()`](https://example.com/api)\n"
        )

    @pytest.mark.parametrize(
        ("link", "expected"),
        [
            ({"url": "https://example.com"}, "[**Ref**erence](https://example.com)\n"),
            ({"heading": {"id": "h.1"}}, "**Ref**erence [heading: h.1]\n"),
        ],
    )
    def test_link_split_across_style_runs_is_rendered_once(self, link, expected):
        """Style changes inside a link do not split its label or repeat its target."""
        doc = {
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": "Ref",
                                        "textStyle": {"bold": True, "link": link},
                                    }
                                },
                                {
                                    "textRun": {
                                        "content": "erence\n",
                                        "textStyle": {"link": link},
                                    }
                                },
                            ]
                        }
                    }
                ]
            }
        }

        assert convert_doc_to_markdown(doc) == expected


class TestHeadings:
    def test_title(self):
        md = convert_doc_to_markdown(HEADINGS_DOC)
        assert "# Title" in md

    def test_h1(self):
        md = convert_doc_to_markdown(HEADINGS_DOC)
        assert "# Heading one" in md

    def test_h2(self):
        md = convert_doc_to_markdown(HEADINGS_DOC)
        assert "## Heading two" in md


class TestTables:
    def test_table_header(self):
        md = convert_doc_to_markdown(TABLE_DOC)
        assert "| Name | Age |" in md

    def test_table_separator(self):
        md = convert_doc_to_markdown(TABLE_DOC)
        assert "| --- | --- |" in md

    def test_table_row(self):
        md = convert_doc_to_markdown(TABLE_DOC)
        assert "| Alice | 30 |" in md


def _numbered_list_doc(
    items: list[tuple[str, int]],
    nesting_levels: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a doc with one numbered list from (text, nesting level) pairs."""
    content = [{"sectionBreak": {"sectionStyle": {}}}]
    for text, level in items:
        content.append(
            {
                "paragraph": {
                    "elements": [
                        {"textRun": {"content": f"{text}\n", "textStyle": {}}}
                    ],
                    "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                    "bullet": {"listId": "kix.num001", "nestingLevel": level},
                }
            }
        )
    return {
        "title": "Numbered List Test",
        "lists": {
            "kix.num001": {
                "listProperties": {
                    "nestingLevels": nesting_levels
                    or [
                        {"glyphType": "DECIMAL"},
                        {"glyphType": "ALPHA"},
                        {"glyphType": "ROMAN"},
                    ]
                }
            }
        },
        "body": {"content": content},
    }


def _list_items_by_depth(markdown: str) -> list[tuple[int, str]]:
    """Return (depth, text) for each list item as a CommonMark parser nests it."""
    depth, items = 0, []
    for token in MarkdownIt().parse(markdown):
        if token.type in ("bullet_list_open", "ordered_list_open"):
            depth += 1
        elif token.type in ("bullet_list_close", "ordered_list_close"):
            depth -= 1
        elif token.type == "inline":
            items.append((depth, token.content))
    return items


class TestLists:
    def test_unordered(self):
        md = convert_doc_to_markdown(LIST_DOC)
        assert "- Item one" in md
        assert "- Item two" in md

    def test_nested_numbering_restarts_under_each_parent(self) -> None:
        doc = _numbered_list_doc(
            [
                ("First step", 0),
                ("Detail A", 1),
                ("Detail B", 1),
                ("Second step", 0),
                ("Detail C", 1),
                ("Sub detail", 2),
                ("Detail D", 1),
                ("Sub detail", 2),
            ]
        )
        assert convert_doc_to_markdown(doc) == (
            "1. First step\n"
            "   1. Detail A\n"
            "   2. Detail B\n"
            "2. Second step\n"
            "   1. Detail C\n"
            "      1. Sub detail\n"
            "   2. Detail D\n"
            "      1. Sub detail\n"
        )

    def test_other_list_item_does_not_restart_nested_numbering(self) -> None:
        doc = _numbered_list_doc(
            [("First step", 0), ("Detail A", 1), ("Other list", 0), ("Detail B", 1)]
        )
        doc["lists"]["kix.num002"] = doc["lists"]["kix.num001"]
        doc["body"]["content"][3]["paragraph"]["bullet"]["listId"] = "kix.num002"
        md = convert_doc_to_markdown(doc)
        assert md == (
            "1. First step\n   1. Detail A\n1. Other list\n\n   2. Detail B\n"
        )
        assert _list_items_by_depth(md)[-1] == (2, "Detail B")

    def test_empty_parent_item_restarts_nested_numbering(self) -> None:
        doc = _numbered_list_doc(
            [("Parent", 0), ("Child A", 1), ("", 0), ("Child B", 1)]
        )
        assert convert_doc_to_markdown(doc) == (
            "1. Parent\n   1. Child A\n   1. Child B\n"
        )

    def test_bullet_items_nest_under_numbered_items(self) -> None:
        doc = _numbered_list_doc(
            [("Install", 0), ("Needs Python", 1), ("Configure", 0), ("Set token", 1)],
            nesting_levels=[{"glyphType": "DECIMAL"}, {"glyphSymbol": "●"}],
        )
        md = convert_doc_to_markdown(doc)
        assert md == "1. Install\n   - Needs Python\n2. Configure\n   - Set token\n"
        assert _list_items_by_depth(md) == [
            (1, "Install"),
            (2, "Needs Python"),
            (1, "Configure"),
            (2, "Set token"),
        ]

    def test_items_nest_under_two_digit_numbers(self) -> None:
        items = [(f"Step {i}", 0) for i in range(1, 11)]
        doc = _numbered_list_doc(items + [("Detail", 1), ("Sub detail", 2)])
        md = convert_doc_to_markdown(doc)
        assert md.endswith("10. Step 10\n    1. Detail\n       1. Sub detail\n")
        assert _list_items_by_depth(md)[-3:] == [
            (1, "Step 10"),
            (2, "Detail"),
            (3, "Sub detail"),
        ]

    @pytest.mark.parametrize(
        "separator",
        [
            {"paragraph": {"elements": [{"textRun": {"content": "Note\n"}}]}},
            TABLE_DOC["body"]["content"][1],
        ],
        ids=["paragraph", "table"],
    )
    def test_item_after_list_break_ignores_earlier_list(
        self, separator: dict[str, Any]
    ) -> None:
        items = [(f"Step {i}", 0) for i in range(1, 11)]
        doc = _numbered_list_doc(items + [("Detail", 1)])
        doc["body"]["content"].insert(-1, separator)
        assert convert_doc_to_markdown(doc).endswith("\n\n   1. Detail\n")

    def test_skipped_level_nests_under_current_parent(self) -> None:
        doc = _numbered_list_doc([("A", 0), ("B", 1), ("C", 2), ("D", 0), ("E", 3)])
        assert convert_doc_to_markdown(doc) == (
            "1. A\n   1. B\n      1. C\n2. D\n   - E\n"
        )


CHECKLIST_DOC = {
    "title": "Checklist Test",
    "lists": {
        "kix.checklist001": {
            "listProperties": {
                "nestingLevels": [
                    {"glyphType": "GLYPH_TYPE_UNSPECIFIED"},
                ]
            }
        }
    },
    "body": {
        "content": [
            {"sectionBreak": {"sectionStyle": {}}},
            {
                "paragraph": {
                    "elements": [
                        {"textRun": {"content": "Buy groceries\n", "textStyle": {}}}
                    ],
                    "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                    "bullet": {"listId": "kix.checklist001", "nestingLevel": 0},
                }
            },
            {
                "paragraph": {
                    "elements": [
                        {
                            "textRun": {
                                "content": "Walk the dog\n",
                                "textStyle": {"strikethrough": True},
                            }
                        }
                    ],
                    "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                    "bullet": {"listId": "kix.checklist001", "nestingLevel": 0},
                }
            },
        ]
    },
}


class TestChecklists:
    def test_unchecked(self):
        md = convert_doc_to_markdown(CHECKLIST_DOC)
        assert "- [ ] Buy groceries" in md

    def test_checked(self):
        md = convert_doc_to_markdown(CHECKLIST_DOC)
        assert "- [x] Walk the dog" in md

    def test_checked_no_strikethrough(self):
        """Checked items should not have redundant ~~strikethrough~~ markdown."""
        md = convert_doc_to_markdown(CHECKLIST_DOC)
        assert "~~Walk the dog~~" not in md

    def test_regular_bullet_not_checklist(self):
        """Bullet lists with glyphSymbol should remain as plain bullets."""
        md = convert_doc_to_markdown(LIST_DOC)
        assert "[ ]" not in md
        assert "[x]" not in md

    def test_export_state_overrides_strikethrough_guess(self):
        states = parse_checklist_states(
            "- [x] **Buy** [groceries](https://example.com)\n- [ ] ~~Walk the dog~~\n"
        )
        md = convert_doc_to_markdown(CHECKLIST_DOC, checklist_states=states)
        assert "- [x] Buy groceries" in md
        assert "- [ ] ~~Walk the dog~~" in md

    def test_ambiguous_or_missing_export_state_falls_back(self):
        states = parse_checklist_states("- [x] Buy groceries\n- [ ] Buy groceries\n")
        md = convert_doc_to_markdown(CHECKLIST_DOC, checklist_states=states)
        assert "- [ ] Buy groceries" in md
        assert "- [x] Walk the dog" in md


PERSON_CHIP_DOC = {
    "title": "Person Chip Test",
    "body": {
        "content": [
            {"sectionBreak": {"sectionStyle": {}}},
            {
                "paragraph": {
                    "elements": [
                        {"textRun": {"content": "Assigned to ", "textStyle": {}}},
                        {
                            "person": {
                                "personProperties": {
                                    "name": "Alice Smith",
                                    "email": "alice@example.com",
                                }
                            }
                        },
                        {"textRun": {"content": " for review.\n", "textStyle": {}}},
                    ],
                    "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                }
            },
        ]
    },
}

RICH_LINK_CHIP_DOC = {
    "title": "Rich Link Chip Test",
    "body": {
        "content": [
            {"sectionBreak": {"sectionStyle": {}}},
            {
                "paragraph": {
                    "elements": [
                        {"textRun": {"content": "See ", "textStyle": {}}},
                        {
                            "richLink": {
                                "richLinkProperties": {
                                    "title": "Project Plan",
                                    "uri": "https://docs.google.com/document/d/abc123",
                                }
                            }
                        },
                        {"textRun": {"content": " for details.\n", "textStyle": {}}},
                    ],
                    "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                }
            },
        ]
    },
}


class TestSmartChips:
    def test_person_chip(self):
        md = convert_doc_to_markdown(PERSON_CHIP_DOC)
        assert "[Alice Smith](mailto:alice@example.com)" in md

    def test_person_chip_in_context(self):
        md = convert_doc_to_markdown(PERSON_CHIP_DOC)
        assert "Assigned to [Alice Smith](mailto:alice@example.com) for review." in md

    def test_person_chip_name_only(self):
        doc = {
            "title": "Test",
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {"person": {"personProperties": {"name": "Bob Jones"}}}
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert "Bob Jones" in md

    def test_person_chip_email_only(self):
        doc = {
            "title": "Test",
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "person": {
                                        "personProperties": {"email": "bob@example.com"}
                                    }
                                }
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert "[bob@example.com](mailto:bob@example.com)" in md

    def test_rich_link_chip(self):
        md = convert_doc_to_markdown(RICH_LINK_CHIP_DOC)
        assert "[Project Plan](https://docs.google.com/document/d/abc123)" in md

    def test_rich_link_chip_in_context(self):
        md = convert_doc_to_markdown(RICH_LINK_CHIP_DOC)
        assert (
            "See [Project Plan](https://docs.google.com/document/d/abc123) for details."
            in md
        )

    def test_rich_link_uri_only(self):
        doc = {
            "title": "Test",
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "richLink": {
                                        "richLinkProperties": {
                                            "uri": "https://example.com"
                                        }
                                    }
                                }
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert md == "https://example.com\n"

    def test_date_chip_display_text(self):
        doc = {
            "title": "Test",
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": "Due by ",
                                        "textStyle": {},
                                    }
                                },
                                {
                                    "dateElement": {
                                        "dateElementProperties": {
                                            "displayText": "Mar 31, 2026",
                                            "timestamp": "2026-03-31T00:00:00Z",
                                        }
                                    }
                                },
                                {
                                    "textRun": {
                                        "content": " please.\n",
                                        "textStyle": {},
                                    }
                                },
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert "Due by Mar 31, 2026 please." in md

    def test_date_chip_timestamp_fallback(self):
        doc = {
            "title": "Test",
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "dateElement": {
                                        "dateElementProperties": {
                                            "timestamp": "2026-01-15T00:00:00Z",
                                        }
                                    }
                                }
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert "2026-01-15" in md

    def test_dropdown_chip_renders_selected_value_in_table(self):
        def cell(*elements):
            return {"content": [{"paragraph": {"elements": list(elements)}}]}

        def dropdown(display_value):
            return {
                "dropdown": {
                    "dropdownId": "kix.dd1",
                    "dropdownProperties": {
                        "dropdownDefinitionId": "kix.def1",
                        "selectedOptionId": "dropdownItem.open",
                        "displayValue": display_value,
                    },
                }
            }

        def text(content):
            return {"textRun": {"content": content}}

        doc = {
            "title": "Test",
            "body": {
                "content": [
                    {
                        "table": {
                            "tableRows": [
                                {
                                    "tableCells": [
                                        cell(text("Task\n")),
                                        cell(text("Status\n")),
                                    ]
                                },
                                {
                                    "tableCells": [
                                        cell(text("Fix access\n")),
                                        cell(dropdown("Completed"), text("\n")),
                                    ]
                                },
                                {
                                    "tableCells": [
                                        cell(text("Try venue\n")),
                                        cell(dropdown("Open | Blocked"), text("\n")),
                                    ]
                                },
                            ]
                        }
                    }
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert "| Fix access | Completed |" in md
        assert "| Try venue | Open \\| Blocked |" in md

    def test_dropdown_chip_without_value(self):
        doc = {
            "title": "Test",
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {"textRun": {"content": "Status: "}},
                                {"dropdown": {"dropdownProperties": {}}},
                                {"textRun": {"content": "\n"}},
                            ]
                        }
                    }
                ]
            },
        }
        assert convert_doc_to_markdown(doc) == "Status:\n"

    def test_inline_image(self):
        doc = {
            "title": "Test",
            "inlineObjects": {
                "kix.obj1": {
                    "inlineObjectProperties": {
                        "embeddedObject": {
                            "title": "Logo",
                            "imageProperties": {
                                "contentUri": "https://example.com/logo.png"
                            },
                        }
                    }
                }
            },
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {"inlineObjectElement": {"inlineObjectId": "kix.obj1"}}
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert "![Logo](https://example.com/logo.png)" in md

    def test_inline_image_no_uri(self):
        doc = {
            "title": "Test",
            "inlineObjects": {
                "kix.obj1": {
                    "inlineObjectProperties": {"embeddedObject": {"title": "Chart"}}
                }
            },
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {"inlineObjectElement": {"inlineObjectId": "kix.obj1"}}
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert "[Image: Chart]" in md

    def test_footnote_reference(self):
        doc = {
            "title": "Test",
            "footnotes": {
                "kix.fn1": {
                    "content": [
                        {
                            "paragraph": {
                                "elements": [
                                    {
                                        "textRun": {
                                            "content": "See the appendix.\n",
                                            "textStyle": {},
                                        }
                                    }
                                ]
                            }
                        }
                    ]
                }
            },
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": "Important claim",
                                        "textStyle": {},
                                    }
                                },
                                {"footnoteReference": {"footnoteId": "kix.fn1"}},
                                {
                                    "textRun": {
                                        "content": " and more text.\n",
                                        "textStyle": {},
                                    }
                                },
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert "Important claim[^kix.fn1] and more text." in md
        assert "[^kix.fn1]: See the appendix." in md

    def test_footnote_reference_preserves_rich_inline_content(self):
        doc = {
            "title": "Test",
            "inlineObjects": {
                "kix.inline1": {
                    "inlineObjectProperties": {
                        "embeddedObject": {
                            "title": "Chart",
                            "imageProperties": {
                                "contentUri": "https://cdn.example.com/chart.png"
                            },
                        }
                    }
                }
            },
            "footnotes": {
                "kix.fn1": {
                    "content": [
                        {
                            "paragraph": {
                                "elements": [
                                    {
                                        "textRun": {
                                            "content": "See ",
                                            "textStyle": {},
                                        }
                                    },
                                    {
                                        "textRun": {
                                            "content": "styled",
                                            "textStyle": {"bold": True},
                                        }
                                    },
                                    {
                                        "textRun": {
                                            "content": " ",
                                            "textStyle": {},
                                        }
                                    },
                                    {
                                        "textRun": {
                                            "content": "link",
                                            "textStyle": {
                                                "link": {
                                                    "url": "https://example.com/link"
                                                }
                                            },
                                        }
                                    },
                                    {
                                        "textRun": {
                                            "content": " ",
                                            "textStyle": {},
                                        }
                                    },
                                    {
                                        "person": {
                                            "personProperties": {
                                                "name": "Ada Lovelace",
                                                "email": "ada@example.com",
                                            }
                                        }
                                    },
                                    {
                                        "textRun": {
                                            "content": " ",
                                            "textStyle": {},
                                        }
                                    },
                                    {
                                        "richLink": {
                                            "richLinkProperties": {
                                                "title": "Project Plan",
                                                "uri": "https://example.com/plan",
                                            }
                                        }
                                    },
                                    {
                                        "textRun": {
                                            "content": " ",
                                            "textStyle": {},
                                        }
                                    },
                                    {
                                        "inlineObjectElement": {
                                            "inlineObjectId": "kix.inline1"
                                        }
                                    },
                                    {
                                        "textRun": {
                                            "content": "\n",
                                            "textStyle": {},
                                        }
                                    },
                                ]
                            }
                        }
                    ]
                }
            },
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": "Important claim",
                                        "textStyle": {},
                                    }
                                },
                                {"footnoteReference": {"footnoteId": "kix.fn1"}},
                                {
                                    "textRun": {
                                        "content": ".\n",
                                        "textStyle": {},
                                    }
                                },
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            },
        }

        md = convert_doc_to_markdown(doc)

        assert "Important claim[^kix.fn1]." in md
        assert (
            "[^kix.fn1]: See **styled** [link](https://example.com/link) "
            "[Ada Lovelace](mailto:ada@example.com) "
            "[Project Plan](https://example.com/plan) "
            "![Chart](https://cdn.example.com/chart.png)"
        ) in md

    def test_horizontal_rule(self):
        doc = {
            "title": "Test",
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": "Above\n",
                                        "textStyle": {},
                                    }
                                }
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    },
                    {
                        "paragraph": {
                            "elements": [{"horizontalRule": {}}],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    },
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": "Below\n",
                                        "textStyle": {},
                                    }
                                }
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    },
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert "---" in md

    def test_auto_text_page_number(self):
        doc = {
            "title": "Test",
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": "Page ",
                                        "textStyle": {},
                                    }
                                },
                                {"autoText": {"type": "PAGE_NUMBER"}},
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert "Page [Page #]" in md

    def test_equation_placeholder(self):
        doc = {
            "title": "Test",
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": "The formula is ",
                                        "textStyle": {},
                                    }
                                },
                                {"equation": {}},
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert "The formula is [Equation]" in md

    def test_page_break_marker(self):
        """Page breaks separate surrounding text with an explicit marker."""
        doc = {
            "title": "Test",
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": "Before",
                                        "textStyle": {},
                                    }
                                },
                                {"pageBreak": {}},
                                {
                                    "textRun": {
                                        "content": "After\n",
                                        "textStyle": {},
                                    }
                                },
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            },
        }
        md = convert_doc_to_markdown(doc)
        assert "Before[Page Break]After" in md

    def test_column_and_section_break_markers(self):
        """Authored breaks are visible; the API's leading section break is not."""
        doc = {
            "title": "Test",
            "body": {
                "content": [
                    {"sectionBreak": {}},
                    {
                        "paragraph": {
                            "elements": [
                                {"textRun": {"content": "Before", "textStyle": {}}},
                                {"columnBreak": {}},
                                {"textRun": {"content": "After\n", "textStyle": {}}},
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    },
                    {"sectionBreak": {}},
                    {
                        "paragraph": {
                            "elements": [
                                {"textRun": {"content": "Next\n", "textStyle": {}}},
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    },
                ]
            },
        }

        md = convert_doc_to_markdown(doc)
        assert md == "Before[Column Break]After\n\n[Section Break]\n\nNext\n"


class TestEmptyDoc:
    def test_empty(self):
        md = convert_doc_to_markdown({"title": "Empty", "body": {"content": []}})
        assert md.strip() == ""


def _make_tab(title, tab_id, text):
    """Helper to build a tab structure with a single paragraph."""
    return {
        "tabProperties": {"title": title, "tabId": tab_id},
        "documentTab": {
            "body": {
                "content": [
                    {
                        "paragraph": {
                            "elements": [
                                {
                                    "textRun": {
                                        "content": f"{text}\n",
                                        "textStyle": {},
                                    }
                                }
                            ],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        }
                    }
                ]
            }
        },
    }


class TestDocumentTabs:
    def test_single_tab_no_heading(self):
        """A single-tab doc should render without a tab heading."""
        doc = {"tabs": [_make_tab("Main", "t1", "Hello world")]}
        md = convert_doc_to_markdown(doc)
        assert "Hello world" in md
        assert "# Main" not in md

    def test_multi_tab_headings(self):
        """Multi-tab docs should get a heading per tab."""
        doc = {
            "tabs": [
                _make_tab("Overview", "t1", "First tab content"),
                _make_tab("Details", "t2", "Second tab content"),
            ]
        }
        md = convert_doc_to_markdown(doc)
        assert "# Overview" in md
        assert "First tab content" in md
        assert "# Details" in md
        assert "Second tab content" in md

    def test_multi_tab_keeps_empty_tabs(self):
        """Empty tabs should still render a heading in multi-tab docs."""
        doc = {
            "tabs": [
                _make_tab("Overview", "t1", "First tab content"),
                _make_tab("Empty", "t2", ""),
            ]
        }
        md = convert_doc_to_markdown(doc)
        assert "# Overview" in md
        assert "First tab content" in md
        assert "# Empty" in md

    def test_child_tabs(self):
        """Child tabs should be flattened and rendered."""
        parent = _make_tab("Parent", "t1", "Parent content")
        child = _make_tab("Child", "t2", "Child content")
        parent["childTabs"] = [child]
        doc = {"tabs": [parent]}
        md = convert_doc_to_markdown(doc)
        assert "# Parent" in md
        assert "Parent content" in md
        assert "# Child" in md
        assert "Child content" in md

    def test_legacy_body_fallback(self):
        """Docs without tabs should still work via legacy body field."""
        md = convert_doc_to_markdown(SIMPLE_DOC)
        assert "Hello world" in md


# --- Comment parsing tests ---


class TestParseComments:
    def test_filters_resolved(self):
        response = {
            "comments": [
                {
                    "content": "open",
                    "resolved": False,
                    "author": {"displayName": "A"},
                    "replies": [],
                },
                {
                    "content": "closed",
                    "resolved": True,
                    "author": {"displayName": "B"},
                    "replies": [],
                },
            ]
        }
        result = parse_drive_comments(response, include_resolved=False)
        assert len(result) == 1
        assert result[0]["content"] == "open"

    def test_includes_resolved(self):
        response = {
            "comments": [
                {
                    "content": "open",
                    "resolved": False,
                    "author": {"displayName": "A"},
                    "replies": [],
                },
                {
                    "content": "closed",
                    "resolved": True,
                    "author": {"displayName": "B"},
                    "replies": [],
                },
            ]
        }
        result = parse_drive_comments(response, include_resolved=True)
        assert len(result) == 2

    def test_anchor_text(self):
        response = {
            "comments": [
                {
                    "content": "note",
                    "resolved": False,
                    "author": {"displayName": "A"},
                    "quotedFileContent": {"value": "highlighted text"},
                    "replies": [],
                }
            ]
        }
        result = parse_drive_comments(response)
        assert result[0]["anchor_text"] == "highlighted text"


# --- Comment formatting tests ---


class TestInlineComments:
    def test_inserts_footnote(self):
        md = "Some text here."
        comments = [
            {
                "author": "Alice",
                "content": "Note.",
                "anchor_text": "text",
                "replies": [],
                "resolved": False,
            }
        ]
        result = format_comments_inline(md, comments)
        assert "text[^c1]" in result
        assert "[^c1]: **Alice**: Note." in result

    @pytest.mark.parametrize("resolved", [True, False])
    def test_resolved_status_matches_appendix(self, resolved: bool) -> None:
        comment = {
            "author": "Alice",
            "content": "Note.",
            "anchor_text": "text",
            "replies": [{"author": "Bob", "content": "Done."}],
            "resolved": resolved,
        }
        inline = format_comments_inline("Some text here.", [comment])
        appendix = format_comments_inline("No match.", [comment])

        assert "[^c1]: **Alice**" in inline
        assert ": Note." in inline
        assert "    - **Bob**: Done." in inline
        for result in (inline, appendix):
            assert ("*(Resolved)*" in result) is resolved

    def test_multiline_comment_stays_in_footnote(self) -> None:
        comment = {
            "author": "Alice",
            "content": "First.\n\n\nSecond.",
            "replies": [{"author": "Bob", "content": "Done.\n\n\nMore."}],
            "anchor_text": "text",
            "resolved": True,
        }
        result = format_comments_inline("Some text here.", [comment])
        assert (
            "[^c1]: **Alice** *(Resolved)*: First.\n\n    Second.\n\n"
            "    - **Bob**: Done.\n\n        More."
        ) in result

    def test_trailing_newlines_do_not_end_footnote_before_replies(self) -> None:
        comment = {
            "author": "Alice",
            "content": "Note.\n",
            "anchor_text": "text",
            "replies": [
                {"author": "Bob", "content": "One.\r\n  "},
                {"author": "Carol", "content": "Two."},
            ],
        }
        result = format_comments_inline("Some text here.", [comment])
        assert "Note.\n\n    - **Bob**: One.\n\n    - **Carol**: Two." in result

    def test_unmatched_goes_to_appendix(self):
        md = "No match."
        comments = [
            {
                "author": "Alice",
                "content": "Note.",
                "anchor_text": "missing",
                "replies": [],
                "resolved": False,
            }
        ]
        result = format_comments_inline(md, comments)
        assert "## Comments" in result
        assert "> missing" in result


class TestAppendixComments:
    def test_structure(self):
        comments = [
            {
                "author": "Alice",
                "content": "Note.",
                "anchor_text": "some text",
                "replies": [],
                "resolved": False,
            }
        ]
        result = format_comments_appendix(comments)
        assert "## Comments" in result
        assert "> some text" in result
        assert "**Alice**: Note." in result

    def test_empty(self):
        assert format_comments_appendix([]).strip() == ""
