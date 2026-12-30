"""
Tests for update_paragraph_style batch operation support.

Covers the helpers, validation, and batch manager integration.
"""

import pytest
from unittest.mock import AsyncMock, Mock

from gdocs import docs_tools
from gdocs.docs_helpers import (
    build_paragraph_style,
    create_update_paragraph_style_request,
)
from gdocs.managers.validation_manager import ValidationManager


def _unwrap(tool):
    """Unwrap the decorated tool function to the original implementation."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


class TestBuildParagraphStyle:
    def test_no_params_returns_empty(self):
        style, fields = build_paragraph_style()
        assert style == {}
        assert fields == []

    def test_heading_zero_maps_to_normal_text(self):
        style, fields = build_paragraph_style(heading_level=0)
        assert style["namedStyleType"] == "NORMAL_TEXT"

    def test_heading_maps_to_named_style(self):
        style, _ = build_paragraph_style(heading_level=3)
        assert style["namedStyleType"] == "HEADING_3"

    def test_named_style_type_accepts_title(self):
        style, fields = build_paragraph_style(named_style_type="TITLE")
        assert style["namedStyleType"] == "TITLE"
        assert fields == ["namedStyleType"]

    def test_heading_out_of_range_raises(self):
        with pytest.raises(ValueError):
            build_paragraph_style(heading_level=7)

    def test_line_spacing_scaled_to_percentage(self):
        style, _ = build_paragraph_style(line_spacing=1.5)
        assert style["lineSpacing"] == 150.0

    def test_dimension_field_uses_pt_unit(self):
        style, _ = build_paragraph_style(indent_start=36.0)
        assert style["indentStart"] == {"magnitude": 36.0, "unit": "PT"}

    def test_multiple_params_combined(self):
        style, fields = build_paragraph_style(
            heading_level=2, alignment="CENTER", space_below=12.0
        )
        assert len(fields) == 3
        assert style["alignment"] == "CENTER"

    def test_paragraph_border_applies_only_selected_edge(self):
        style, fields = build_paragraph_style(
            border_edges=["left"],
            border_color="#FF0000",
            border_width=2.5,
            border_padding=4,
            border_dash="DASH",
        )

        assert fields == ["borderLeft"]
        assert style["borderLeft"] == {
            "color": {"color": {"rgbColor": {"red": 1.0, "green": 0.0, "blue": 0.0}}},
            "width": {"magnitude": 2.5, "unit": "PT"},
            "padding": {"magnitude": 4, "unit": "PT"},
            "dashStyle": "DASH",
        }

    def test_empty_border_edges_rejected(self):
        with pytest.raises(ValueError, match="at least one edge"):
            build_paragraph_style(border_edges=[], border_color="#FF0000")


class TestCreateUpdateParagraphStyleRequest:
    def test_returns_none_when_no_styles(self):
        assert create_update_paragraph_style_request(1, 10) is None

    def test_zero_start_maps_to_first_writable_body_position(self):
        result = create_update_paragraph_style_request(0, 10, heading_level=1)
        inner = result["updateParagraphStyle"]
        assert inner["range"] == {"startIndex": 1, "endIndex": 10}

    def test_produces_correct_api_structure(self):
        result = create_update_paragraph_style_request(1, 10, heading_level=1)
        inner = result["updateParagraphStyle"]
        assert inner["range"] == {"startIndex": 1, "endIndex": 10}
        assert inner["paragraphStyle"]["namedStyleType"] == "HEADING_1"
        assert inner["fields"] == "namedStyleType"

    def test_supports_subtitle_named_style(self):
        result = create_update_paragraph_style_request(
            1, 10, named_style_type="SUBTITLE"
        )
        inner = result["updateParagraphStyle"]
        assert inner["paragraphStyle"]["namedStyleType"] == "SUBTITLE"
        assert inner["fields"] == "namedStyleType"


class TestValidateParagraphStyleParams:
    @pytest.fixture()
    def vm(self):
        return ValidationManager()

    def test_all_none_rejected(self, vm):
        is_valid, _ = vm.validate_paragraph_style_params()
        assert not is_valid

    def test_wrong_types_rejected(self, vm):
        assert not vm.validate_paragraph_style_params(heading_level=1.5)[0]
        assert not vm.validate_paragraph_style_params(alignment=123)[0]
        assert not vm.validate_paragraph_style_params(line_spacing="double")[0]

    def test_negative_indent_start_rejected(self, vm):
        is_valid, msg = vm.validate_paragraph_style_params(indent_start=-5.0)
        assert not is_valid
        assert "non-negative" in msg

    def test_negative_indent_first_line_allowed(self, vm):
        """Hanging indent requires negative first-line indent."""
        assert vm.validate_paragraph_style_params(indent_first_line=-18.0)[0]

    def test_named_style_type_accepts_title_and_subtitle(self, vm):
        assert vm.validate_paragraph_style_params(named_style_type="TITLE")[0]
        assert vm.validate_paragraph_style_params(named_style_type="SUBTITLE")[0]

    def test_heading_level_and_named_style_type_are_mutually_exclusive(self, vm):
        is_valid, msg = vm.validate_paragraph_style_params(
            heading_level=1, named_style_type="TITLE"
        )
        assert not is_valid
        assert "mutually exclusive" in msg

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("border_width", float("nan")),
            ("border_width", float("inf")),
            ("border_padding", float("nan")),
            ("border_padding", float("inf")),
        ],
    )
    def test_non_finite_border_dimensions_rejected(self, vm, field, value):
        is_valid, msg = vm.validate_paragraph_style_params(**{field: value})
        assert not is_valid
        assert f"{field} must be finite" in msg

    def test_empty_border_edges_rejected(self, vm):
        is_valid, msg = vm.validate_paragraph_style_params(border_edges=[])
        assert not is_valid
        assert "at least one edge" in msg

    def test_batch_validation_wired_up(self, vm):
        valid_ops = [
            {
                "type": "update_paragraph_style",
                "start_index": 1,
                "end_index": 20,
                "heading_level": 2,
            },
        ]
        assert vm.validate_batch_operations(valid_ops)[0]

        no_style_ops = [
            {"type": "update_paragraph_style", "start_index": 1, "end_index": 20},
        ]
        assert not vm.validate_batch_operations(no_style_ops)[0]


class TestBatchManagerIntegration:
    @pytest.fixture()
    def manager(self):
        from gdocs.managers.batch_operation_manager import BatchOperationManager

        return BatchOperationManager(Mock())

    def test_build_request_and_description(self, manager):
        op = {
            "type": "update_paragraph_style",
            "start_index": 1,
            "end_index": 50,
            "heading_level": 2,
            "alignment": "CENTER",
            "line_spacing": 1.5,
        }
        request, desc = manager._build_operation_request(op, "update_paragraph_style")
        assert "updateParagraphStyle" in request
        assert "heading: H2" in desc
        assert "1.5x" in desc

    def test_build_request_and_description_for_named_style_type(self, manager):
        op = {
            "type": "update_paragraph_style",
            "start_index": 1,
            "end_index": 50,
            "named_style_type": "TITLE",
        }
        request, desc = manager._build_operation_request(op, "update_paragraph_style")
        assert (
            request["updateParagraphStyle"]["paragraphStyle"]["namedStyleType"]
            == "TITLE"
        )
        assert "named style: TITLE" in desc

    def test_build_request_normalizes_zero_start_index(self, manager):
        op = {
            "type": "update_paragraph_style",
            "start_index": 0,
            "end_index": 20,
            "heading_level": 1,
        }
        request, desc = manager._build_operation_request(op, "update_paragraph_style")
        assert request["updateParagraphStyle"]["range"] == {
            "startIndex": 1,
            "endIndex": 20,
        }
        assert "paragraph style 0-20" in desc

    def test_border_only_request_has_useful_description(self, manager):
        op = {
            "type": "update_paragraph_style",
            "start_index": 1,
            "end_index": 20,
            "border_edges": ["left"],
            "border_width": 2,
        }

        _, desc = manager._build_operation_request(op, "update_paragraph_style")

        assert "border edges: ['left']" in desc
        assert "border width: 2pt" in desc

    @pytest.mark.asyncio
    async def test_end_to_end_execute(self, manager):
        manager._execute_batch_requests = AsyncMock(return_value={"replies": [{}]})
        success, message, meta = await manager.execute_batch_operations(
            "doc-123",
            [
                {
                    "type": "update_paragraph_style",
                    "start_index": 1,
                    "end_index": 20,
                    "heading_level": 1,
                }
            ],
        )
        assert success
        assert meta["operations_count"] == 1

    @pytest.mark.asyncio
    async def test_end_to_end_execute_with_named_style_type(self, manager):
        manager._execute_batch_requests = AsyncMock(return_value={"replies": [{}]})
        success, message, meta = await manager.execute_batch_operations(
            "doc-123",
            [
                {
                    "type": "update_paragraph_style",
                    "start_index": 1,
                    "end_index": 20,
                    "named_style_type": "SUBTITLE",
                }
            ],
        )
        assert success
        assert meta["operations_count"] == 1


class TestPublicToolWiring:
    @pytest.fixture()
    def service(self):
        mock_service = Mock()
        documents = mock_service.documents.return_value
        documents.batchUpdate.return_value.execute.return_value = {"replies": [{}]}
        documents.get.return_value.execute.return_value = {
            "revisionId": "rev-1",
            "body": {
                "content": [
                    {
                        "startIndex": 1,
                        "endIndex": 11,
                        "paragraph": {
                            "elements": [{"textRun": {"content": "Paragraph\n"}}],
                            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                        },
                    }
                ]
            },
        }
        return mock_service

    @pytest.mark.asyncio
    async def test_list_formatting_does_not_bypass_border_validation(self, service):
        result = await _unwrap(docs_tools.update_paragraph_style)(
            service=service,
            user_google_email="user@example.com",
            document_id="a" * 25,
            start_index=1,
            end_index=10,
            border_width=-1,
            list_type="UNORDERED",
        )

        assert result == "Error: border_width must be positive, got -1"
        service.documents.return_value.get.assert_not_called()
        service.documents.return_value.batchUpdate.return_value.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_list_only_formatting_remains_valid(self, service):
        result = await _unwrap(docs_tools.update_paragraph_style)(
            service=service,
            user_google_email="user@example.com",
            document_id="a" * 25,
            start_index=1,
            end_index=10,
            list_type="UNORDERED",
        )

        assert "unordered list" in result
        request = service.documents.return_value.batchUpdate.call_args.kwargs["body"]
        assert "createParagraphBullets" in request["requests"][0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("list_type", [None, "NONE"])
    async def test_bullet_preset_requires_a_list_type(self, service, list_type):
        result = await _unwrap(docs_tools.update_paragraph_style)(
            service=service,
            user_google_email="user@example.com",
            document_id="a" * 25,
            start_index=1,
            end_index=10,
            alignment="CENTER",
            list_type=list_type,
            bullet_preset="BULLET_CHECKBOX",
        )

        assert result.startswith("Error: bullet_preset requires list_type")
        service.documents.return_value.get.assert_not_called()
        service.documents.return_value.batchUpdate.return_value.execute.assert_not_called()
