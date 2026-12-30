"""A service's readonly level holds whatever the other services are granted."""

from collections.abc import Iterator

import pytest
from fastmcp import FastMCP

import gdocs.docs_tools  # noqa: F401
import gdrive.drive_tools  # noqa: F401
import gsheets.sheets_tools  # noqa: F401
import gslides.slides_tools  # noqa: F401
from auth.permissions import set_permissions
from core import tool_registry
from core.server import server
from core.tool_registry import filter_server_tools, get_tool_components
from core.tool_tier_loader import get_tools_for_tier

DRIVE_WRITE_TOOLS = {
    "copy_drive_file",
    "create_drive_file",
    "create_drive_folder",
    "import_to_google_doc",
    "import_to_google_sheets",
    "import_to_google_slides",
    "manage_drive_access",
    "set_drive_file_permissions",
    "update_drive_file",
}


@pytest.fixture(autouse=True)
def _permissions_only(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(tool_registry, "is_oauth21_enabled", lambda: False)
    monkeypatch.setattr(tool_registry, "get_enabled_tools", lambda: None)
    monkeypatch.setattr(tool_registry, "get_disabled_tools", set)
    yield
    set_permissions(None)


def _tools_left(permissions: dict[str, str]) -> set[str]:
    """Filter a copy of the selected services' tools and return the survivors."""
    selected = set(get_tools_for_tier("complete", list(permissions)))
    copy = FastMCP(name="filtered")
    for name, tool in get_tool_components(server).items():
        if name in selected:
            copy.add_tool(tool)
    set_permissions(permissions)
    filter_server_tools(copy)
    return set(get_tool_components(copy))


@pytest.mark.parametrize("level", ["readonly", "readonly+readonly"])
@pytest.mark.parametrize("other", ["docs", "sheets"])
def test_drive_readonly_holds_when_another_service_is_full(
    other: str, level: str
) -> None:
    left = _tools_left({"drive": level, other: "full"})

    assert not left & DRIVE_WRITE_TOOLS
    assert "search_drive_files" in left
    assert _tools_left({other: "full"}) <= left


@pytest.mark.parametrize(
    ("service", "write_tools"),
    [
        ("docs", {"manage_document_comment", "export_doc_to_pdf"}),
        ("sheets", {"manage_spreadsheet_comment"}),
        ("slides", {"manage_presentation_comment"}),
    ],
)
def test_drive_full_does_not_unlock_writes_on_a_readonly_service(
    service: str, write_tools: set[str]
) -> None:
    assert not write_tools & _tools_left({service: "readonly", "drive": "full"})
    assert write_tools <= _tools_left({service: "full", "drive": "full"})


def test_readonly_service_keeps_tools_that_read_through_another_service() -> None:
    left = _tools_left({"slides": "readonly", "drive": "readonly"})

    assert "list_presentation_comments" in left


def test_drive_full_keeps_its_write_tools() -> None:
    assert DRIVE_WRITE_TOOLS <= _tools_left({"drive": "full", "docs": "full"})
