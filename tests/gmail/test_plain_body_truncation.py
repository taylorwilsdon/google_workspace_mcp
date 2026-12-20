"""Plain-text bodies are truncated like HTML-derived ones."""

import pytest

from gmail.gmail_tools import HTML_BODY_TRUNCATE_LIMIT, _format_body_content

_MARKER = "[Content truncated...]"


@pytest.mark.parametrize("body_format", ["text", "html"])
def test_long_plain_body_is_truncated_by_default(body_format: str) -> None:
    body = "x" * (HTML_BODY_TRUNCATE_LIMIT + 500) + "LAST LINE"
    out = _format_body_content(body, "", body_format)
    assert out.endswith(_MARKER)
    assert "LAST LINE" not in out
    assert len(out) <= HTML_BODY_TRUNCATE_LIMIT + len("\n\n" + _MARKER)


@pytest.mark.parametrize("body_format", ["text", "html"])
def test_plain_body_complete_when_limit_is_none(body_format: str) -> None:
    body = "x" * (HTML_BODY_TRUNCATE_LIMIT + 500) + "LAST LINE"
    out = _format_body_content(body, "", body_format, truncate_limit=None)
    assert out == body
    assert _MARKER not in out


def test_short_plain_body_unchanged() -> None:
    assert _format_body_content("hello\n", "") == "hello\n"
