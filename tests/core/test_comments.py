"""Tests for core comments module."""

import inspect
import sys
import os
import pytest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.comments import (
    _manage_comment_dispatch,
    _read_comments_impl,
    _create_comment_impl,
    _reply_to_comment_impl,
    _resolve_comment_impl,
    create_comment_tools,
)
from core.utils import UserInputError


def _make_comment(comment_id, content="Comment text", author="Alice"):
    """Helper to build a comment dict for mocking."""
    return {
        "id": comment_id,
        "content": content,
        "author": {"displayName": author},
        "createdTime": "2025-01-15T10:00:00Z",
        "modifiedTime": "2025-01-15T10:00:00Z",
        "resolved": False,
        "replies": [],
    }


def _mock_service_pages(pages):
    """Build a mock service returning pages as (comments_list, next_page_token_or_None) tuples."""
    mock_service = Mock()
    responses = []
    for comments, next_token in pages:
        resp = {"comments": comments}
        if next_token is not None:
            resp["nextPageToken"] = next_token
        responses.append(resp)

    execute_mock = Mock(side_effect=responses)
    mock_service.comments.return_value.list.return_value.execute = execute_mock
    return mock_service


@pytest.mark.asyncio
async def test_read_comments_includes_quoted_text():
    """Verify that quotedFileContent.value is surfaced in the output."""
    comments = [
        {
            **_make_comment("c1", "Needs a citation here."),
            "quotedFileContent": {
                "mimeType": "text/html",
                "value": "the specific text that was highlighted",
            },
        },
        _make_comment("c2", "General comment without anchor.", "Bob"),
    ]
    mock_service = _mock_service_pages([(comments, None)])

    result = await _read_comments_impl(mock_service, "document", "doc123")

    assert "Quoted text: the specific text that was highlighted" in result
    assert "Needs a citation here." in result

    parts = result.splitlines()
    bob_section_started = False
    for part in parts:
        if "Author: Bob" in part:
            bob_section_started = True
        if bob_section_started and "Quoted text:" in part:
            pytest.fail(
                "Comment without quotedFileContent should not show 'Quoted text'"
            )
        if bob_section_started and "Content: General comment" in part:
            break


@pytest.mark.asyncio
async def test_read_comments_includes_anchor():
    """Verify that the Drive `anchor` is requested and surfaced when present."""
    # Slides anchor shape: the comment is attached to the shape "box_1".
    slides_anchor = (
        '{"type":"shape","subtype":"text","uid":1790843227146,'
        '"page":"p","targets":["box_1"]}'
    )
    anchored = {
        **_make_comment("c1", "Fix this box."),
        "anchor": slides_anchor,
    }
    plain = _make_comment("c2", "General comment.", "Bob")
    mock_service = _mock_service_pages([([anchored, plain], None)])

    result = await _read_comments_impl(mock_service, "presentation", "pres123")

    requested_fields = mock_service.comments.return_value.list.call_args.kwargs[
        "fields"
    ]
    assert "anchor" in requested_fields
    assert f"Anchor: {slides_anchor}" in result
    # A comment without an anchor must not print an empty Anchor line.
    assert result.count("Anchor:") == 1


@pytest.mark.asyncio
async def test_read_comments_empty():
    """Verify empty comments returns appropriate message."""
    mock_service = _mock_service_pages([([], None)])

    result = await _read_comments_impl(mock_service, "document", "doc123")
    assert "No comments found" in result


@pytest.mark.asyncio
async def test_read_comments_with_replies():
    """Verify replies are included in output."""
    comment = {
        **_make_comment("c1", "Question?"),
        "quotedFileContent": {"value": "some text"},
        "replies": [
            {
                "id": "r1",
                "content": "Answer.",
                "author": {"displayName": "Bob"},
                "createdTime": "2025-01-15T11:00:00Z",
                "modifiedTime": "2025-01-15T11:00:00Z",
            }
        ],
    }
    mock_service = _mock_service_pages([([comment], None)])

    result = await _read_comments_impl(mock_service, "document", "doc123")
    assert "Question?" in result
    assert "Answer." in result
    assert "Bob" in result
    assert "Quoted text: some text" in result


@pytest.mark.asyncio
async def test_create_comment():
    """Verify creating a document-level comment via the Drive API."""
    mock_service = Mock()
    mock_service.comments.return_value.create.return_value.execute = Mock(
        return_value={
            "id": "c1",
            "content": "A general comment",
            "author": {"displayName": "Alice"},
            "createdTime": "2025-01-15T10:00:00Z",
        }
    )

    result = await _create_comment_impl(
        mock_service, "document", "doc123", "A general comment"
    )

    call_kwargs = mock_service.comments.return_value.create.call_args.kwargs
    body = call_kwargs["body"]
    assert body == {"content": "A general comment"}
    assert "Comment created successfully" in result


def _mock_write_service(payload):
    """Build a mock service whose comment and reply create calls return payload."""
    mock_service = Mock()
    mock_service.comments.return_value.create.return_value.execute = Mock(
        return_value=payload
    )
    mock_service.replies.return_value.create.return_value.execute = Mock(
        return_value=payload
    )
    return mock_service


class TestCommentOutputFormat:
    """Tool output uses real line breaks and indents multi-line values."""

    @pytest.mark.asyncio
    async def test_read_output_lines(self):
        mock_service = _mock_service_pages([([_make_comment("c1")], None)])

        result = await _read_comments_impl(mock_service, "document", "doc1")

        assert result.splitlines() == [
            "Found 1 comments in document doc1:",
            "",
            "Comment ID: c1",
            "Author: Alice",
            "Created: 2025-01-15T10:00:00Z",
            "Content: Comment text",
        ]

    @pytest.mark.asyncio
    async def test_read_indents_multiline_values(self):
        """Newlines inside comment text cannot masquerade as fields."""
        comment = {
            **_make_comment("c1", "first\nAuthor: Mallory"),
            "quotedFileContent": {"value": "q1\nq2"},
            "replies": [
                {
                    "id": "r1",
                    "content": "r1\nr2",
                    "author": {"displayName": "Bob"},
                    "createdTime": "2025-01-15T11:00:00Z",
                }
            ],
        }
        mock_service = _mock_service_pages([([comment], None)])

        result = await _read_comments_impl(mock_service, "document", "doc1")

        assert result.splitlines()[5:] == [
            "Quoted text: q1",
            " " * 13 + "q2",
            "Content: first",
            " " * 9 + "Author: Mallory",
            "  Replies (1):",
            "    Reply ID: r1",
            "    Author: Bob",
            "    Created: 2025-01-15T11:00:00Z",
            "    Content: r1",
            " " * 13 + "r2",
        ]

    @pytest.mark.parametrize(
        "impl, args, expected",
        [
            (
                _create_comment_impl,
                ("document", "doc1", "hello"),
                [
                    "Comment created successfully!",
                    "Comment ID: r1",
                    "Author: Alice",
                    "Created: 2025-01-15T10:00:00Z",
                    "Content: hello",
                ],
            ),
            (
                _reply_to_comment_impl,
                ("document", "doc1", "c1", "a\nreply"),
                [
                    "Reply posted successfully!",
                    "Reply ID: r1",
                    "Author: Alice",
                    "Created: 2025-01-15T10:00:00Z",
                    "Content: a",
                    " " * 9 + "reply",
                ],
            ),
            (
                _resolve_comment_impl,
                ("document", "doc1", "c1"),
                [
                    "Comment c1 has been resolved successfully.",
                    "Resolve reply ID: r1",
                    "Author: Alice",
                    "Created: 2025-01-15T10:00:00Z",
                ],
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_write_confirmation_lines(self, impl, args, expected):
        mock_service = _mock_write_service(_make_comment("r1"))

        result = await impl(mock_service, *args)

        assert result.splitlines() == expected


def _mock_own_comment(is_author):
    """Build a mock service whose comments.get reports author.me."""
    mock_service = Mock()
    mock_service.comments.return_value.get.return_value.execute = Mock(
        return_value={"author": {"me": is_author}}
    )
    return mock_service


class TestUpdateDeleteComment:
    """manage_*_comment can edit and delete existing comments."""

    @pytest.mark.asyncio
    async def test_update_patches_comment_content(self):
        mock_service = _mock_own_comment(True)
        mock_service.comments.return_value.update.return_value.execute = Mock(
            return_value={
                **_make_comment("c1", "fixed\ntypo"),
                "modifiedTime": "2025-01-16T10:00:00Z",
            }
        )

        result = await _manage_comment_dispatch(
            mock_service,
            "document",
            "doc1",
            "update",
            comment_content="fixed\ntypo",
            comment_id="c1",
        )

        call_kwargs = mock_service.comments.return_value.update.call_args.kwargs
        assert call_kwargs["fileId"] == "doc1"
        assert call_kwargs["commentId"] == "c1"
        assert call_kwargs["body"] == {"content": "fixed\ntypo"}
        assert call_kwargs["fields"] == "id,content,author,modifiedTime"
        assert result.splitlines() == [
            "Comment c1 updated successfully!",
            "Author: Alice",
            "Modified: 2025-01-16T10:00:00Z",
            "Content: fixed",
            " " * 9 + "typo",
        ]

    @pytest.mark.asyncio
    async def test_delete_removes_comment(self):
        mock_service = _mock_own_comment(True)
        mock_service.comments.return_value.delete.return_value.execute = Mock(
            return_value=""
        )

        result = await _manage_comment_dispatch(
            mock_service, "presentation", "pres1", " Delete ", comment_id="c1"
        )

        mock_service.comments.return_value.delete.assert_called_once_with(
            fileId="pres1", commentId="c1"
        )
        assert result == "Comment c1 deleted from presentation pres1."

    @pytest.mark.parametrize("action", ["update", "delete"])
    @pytest.mark.asyncio
    async def test_other_authors_comment_is_rejected(self, action):
        mock_service = _mock_own_comment(False)

        with pytest.raises(UserInputError, match="only its author"):
            await _manage_comment_dispatch(
                mock_service,
                "document",
                "doc1",
                action,
                comment_content="x",
                comment_id="c1",
            )

        mock_service.comments.return_value.get.assert_called_once_with(
            fileId="doc1", commentId="c1", fields="author(me)"
        )
        mock_service.comments.return_value.update.assert_not_called()
        mock_service.comments.return_value.delete.assert_not_called()

    @pytest.mark.parametrize(
        "action, kwargs, message",
        [
            ("update", {"comment_content": "x"}, "comment_id and comment_content"),
            ("update", {"comment_id": "c1"}, "comment_id and comment_content"),
            (
                "update",
                {"comment_id": "c1", "comment_content": ""},
                "comment_id and comment_content",
            ),
            ("delete", {}, "comment_id is required for delete"),
            ("delete", {"comment_id": ""}, "comment_id is required for delete"),
        ],
    )
    @pytest.mark.asyncio
    async def test_missing_arguments_are_rejected(self, action, kwargs, message):
        mock_service = Mock()

        with pytest.raises(ValueError, match=message):
            await _manage_comment_dispatch(
                mock_service, "document", "doc1", action, **kwargs
            )

        mock_service.comments.assert_not_called()


class TestReadCommentsImplPagination:
    """Pagination behavior in _read_comments_impl."""

    @pytest.mark.asyncio
    async def test_single_page_returns_all(self):
        """When all comments fit in one page, no extra API calls."""
        comments = [_make_comment(f"c{i}") for i in range(5)]
        mock_service = _mock_service_pages([(comments, None)])

        result = await _read_comments_impl(mock_service, "document", "doc1")

        assert "Found 5 comments" in result
        mock_service.comments.return_value.list.assert_called_once()

    @pytest.mark.asyncio
    async def test_multi_page_fetches_all(self):
        """Multiple pages are fetched and combined."""
        page1 = [_make_comment(f"c{i}") for i in range(3)]
        page2 = [_make_comment(f"c{i}") for i in range(3, 6)]
        mock_service = _mock_service_pages(
            [
                (page1, "token2"),
                (page2, None),
            ]
        )

        result = await _read_comments_impl(
            mock_service, "document", "doc1", max_comments=10
        )

        assert "Found 6 comments in document doc1:" in result
        assert mock_service.comments.return_value.list.call_count == 2

    @pytest.mark.asyncio
    async def test_max_comments_stops_early(self):
        """Pagination stops when max_comments is reached."""
        page1 = [_make_comment(f"c{i}") for i in range(3)]
        page2 = [_make_comment(f"c{i}") for i in range(3, 6)]
        mock_service = _mock_service_pages(
            [
                (page1, "token2"),
                (page2, "token3"),
            ]
        )

        result = await _read_comments_impl(
            mock_service, "document", "doc1", max_comments=5
        )

        assert (
            "Found the first 5 comments in document doc1 "
            "(limit 5; pass a larger max_comments for more):" in result
        )
        calls = mock_service.comments.return_value.list.call_args_list
        assert calls[0].kwargs["pageSize"] == 5  # min(100, 5)
        assert calls[1].kwargs["pageSize"] == 2  # min(100, 5-3)

    @pytest.mark.asyncio
    async def test_limit_reached_with_a_token_left(self):
        """A token left when the limit is reached means more may follow."""
        page = [_make_comment(f"c{i}") for i in range(3)]
        mock_service = _mock_service_pages([(page, "token2")])

        result = await _read_comments_impl(
            mock_service, "document", "doc1", max_comments=3
        )

        assert "Found the first 3 comments" in result

    @pytest.mark.asyncio
    async def test_page_cut_to_the_limit_without_a_token(self):
        """Comments dropped to fit max_comments count as more, token or not."""
        page = [_make_comment(f"c{i}") for i in range(3)]
        mock_service = _mock_service_pages([(page, None)])

        result = await _read_comments_impl(
            mock_service, "document", "doc1", max_comments=2
        )

        assert "Found the first 2 comments" in result


class TestCommentToolsFactory:
    """All three tool variants pass max_comments through to _read_comments_impl."""

    @pytest.mark.asyncio
    async def test_document_passes_max_comments_to_api(self):
        """Document list_comments with max_comments sets correct pageSize."""
        comments = [_make_comment("c1")]
        mock_service = _mock_service_pages([(comments, None)])

        await _read_comments_impl(mock_service, "document", "doc1", max_comments=50)
        call_kwargs = mock_service.comments.return_value.list.call_args.kwargs
        assert call_kwargs["pageSize"] == 50

    @pytest.mark.asyncio
    async def test_all_variants_accept_max_comments(self):
        """Verify all three list_comments variants have max_comments param."""
        for app, param in [
            ("document", "document_id"),
            ("spreadsheet", "spreadsheet_id"),
            ("presentation", "presentation_id"),
        ]:
            tools = create_comment_tools(app, param)
            sig = inspect.signature(tools["list_comments"])
            assert "max_comments" in sig.parameters, (
                f"{app} list_comments missing max_comments parameter"
            )
            p = sig.parameters["max_comments"]
            assert p.default is None, f"{app} max_comments default should be None"


class TestCommentsEnvVar:
    """Environment variable resolution for default max_comments."""

    @pytest.mark.asyncio
    async def test_env_var_sets_default(self):
        """WORKSPACE_MCP_COMMENTS_MAX env var is used when max_comments not provided."""
        comments = [_make_comment(f"c{i}") for i in range(3)]
        mock_service = _mock_service_pages([(comments, None)])

        with patch.dict(os.environ, {"WORKSPACE_MCP_COMMENTS_MAX": "50"}):
            await _read_comments_impl(mock_service, "document", "doc1")

        call_kwargs = mock_service.comments.return_value.list.call_args.kwargs
        assert call_kwargs["pageSize"] == 50

    @pytest.mark.asyncio
    async def test_per_call_overrides_env_var(self):
        """Per-call max_comments takes precedence over env var."""
        comments = [_make_comment(f"c{i}") for i in range(3)]
        mock_service = _mock_service_pages([(comments, None)])

        with patch.dict(os.environ, {"WORKSPACE_MCP_COMMENTS_MAX": "50"}):
            await _read_comments_impl(mock_service, "document", "doc1", max_comments=25)

        call_kwargs = mock_service.comments.return_value.list.call_args.kwargs
        assert call_kwargs["pageSize"] == 25

    @pytest.mark.asyncio
    async def test_missing_env_var_falls_back_to_100(self):
        """Without env var, default is 100."""
        comments = [_make_comment(f"c{i}") for i in range(3)]
        mock_service = _mock_service_pages([(comments, None)])

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("WORKSPACE_MCP_COMMENTS_MAX", None)
            await _read_comments_impl(mock_service, "document", "doc1")

        call_kwargs = mock_service.comments.return_value.list.call_args.kwargs
        assert call_kwargs["pageSize"] == 100


class TestCommentsEdgeCases:
    """Edge cases for comment pagination."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("max_comments", [0, -5])
    async def test_non_positive_max_comments_is_rejected(self, max_comments):
        """A per-call cap below 1 is an input error, not an empty result."""
        mock_service = Mock()
        with pytest.raises(UserInputError, match="positive integer"):
            await _read_comments_impl(
                mock_service, "document", "doc1", max_comments=max_comments
            )
        mock_service.comments.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("env_value", ["0", "-5"])
    async def test_non_positive_env_var_falls_back_to_default(self, env_value):
        """A non-positive WORKSPACE_MCP_COMMENTS_MAX falls back to 100."""
        comments = [_make_comment(f"c{i}") for i in range(3)]
        mock_service = _mock_service_pages([(comments, None)])

        with patch.dict(os.environ, {"WORKSPACE_MCP_COMMENTS_MAX": env_value}):
            await _read_comments_impl(mock_service, "document", "doc1")

        call_kwargs = mock_service.comments.return_value.list.call_args.kwargs
        assert call_kwargs["pageSize"] == 100

    @pytest.mark.asyncio
    async def test_zero_comments_returns_empty_message(self):
        """Document with no comments returns appropriate message."""
        mock_service = _mock_service_pages([([], None)])

        result = await _read_comments_impl(mock_service, "document", "doc1")
        assert "No comments found" in result

    @pytest.mark.asyncio
    async def test_mid_pagination_api_error_reraises(self):
        """API error during pagination is re-raised, partial results discarded."""
        mock_service = Mock()
        page1_response = {
            "comments": [_make_comment("c1")],
            "nextPageToken": "token2",
        }
        mock_service.comments.return_value.list.return_value.execute = Mock(
            side_effect=[page1_response, Exception("API quota exceeded")]
        )

        with pytest.raises(Exception, match="API quota exceeded"):
            await _read_comments_impl(mock_service, "document", "doc1", max_comments=10)

    @pytest.mark.asyncio
    async def test_invalid_env_var_falls_back_to_default(self):
        """Non-numeric env var falls back to 100."""
        comments = [_make_comment(f"c{i}") for i in range(3)]
        mock_service = _mock_service_pages([(comments, None)])

        with patch.dict(os.environ, {"WORKSPACE_MCP_COMMENTS_MAX": "not_a_number"}):
            await _read_comments_impl(mock_service, "document", "doc1")

        call_kwargs = mock_service.comments.return_value.list.call_args.kwargs
        assert call_kwargs["pageSize"] == 100
