"""Resources, prompts and completions authenticate like tools in OAuth 2.1 mode.

These run the real AuthInfoMiddleware and require_google_service; only the
bearer-token validation and the final credential lookup are stubbed.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp import Client

import auth.service_decorator as service_decorator
import gdrive.drive_helpers as drive_helpers
import gdrive.drive_resources  # noqa: F401
import gdrive.drive_tools as drive_tools
from core.server import server

EMAIL = "alice@example.com"
FILE_ID_REF = {"type": "ref/resource", "uri": "gdrive://files/{file_id}"}


@pytest.fixture
def authenticated(monkeypatch) -> list:
    """An OAuth 2.1 bearer token for EMAIL; returns the (tool, email) of each auth."""
    monkeypatch.setattr(
        "auth.auth_info_middleware.get_access_token",
        lambda: SimpleNamespace(email=EMAIL, claims={}),
    )
    monkeypatch.setattr(service_decorator, "_user_email_is_managed", lambda: True)
    monkeypatch.setattr(service_decorator, "_detect_oauth_version", lambda *_: True)
    return []


def _authenticate_to(monkeypatch, seen: list, service) -> None:
    async def authenticate(_use_oauth21, _name, _version, tool, email, *_rest):
        seen.append((tool, email))
        return service, email

    monkeypatch.setattr(service_decorator, "_authenticate_service", authenticate)


def _drive_service() -> Mock:
    service = Mock()
    service.files.return_value.list.return_value.execute.return_value = {
        "files": [{"id": "a"}]
    }
    service.files.return_value.get.return_value.execute.return_value = {
        "id": "f1",
        "mimeType": "text/plain",
        "name": "notes.txt",
        "size": "2",
    }
    return service


@pytest.mark.asyncio
async def test_completion_identity_reaches_service_decorator(
    monkeypatch, authenticated
):
    _authenticate_to(monkeypatch, authenticated, _drive_service())

    async with Client(server) as client:
        result = await client.complete(FILE_ID_REF, {"name": "file_id", "value": ""})

    assert result.values == ["a"]
    assert authenticated == [("_complete_file_id", EMAIL)]


@pytest.mark.asyncio
async def test_completion_without_granted_scope_is_empty(monkeypatch, authenticated):
    """require_google_service answers a missing scope with a message string."""

    async def lacks_scope(*_args):
        raise service_decorator.GoogleScopeError("lacks drive.readonly")

    monkeypatch.setattr(service_decorator, "_authenticate_service", lacks_scope)

    async with Client(server) as client:
        result = await client.complete(FILE_ID_REF, {"name": "file_id", "value": ""})

    assert result.values == []


@pytest.mark.asyncio
async def test_resource_and_prompt_identity(monkeypatch, authenticated):
    _authenticate_to(monkeypatch, authenticated, _drive_service())
    monkeypatch.setattr(
        drive_helpers, "download_media_bytes", AsyncMock(return_value=b"hi")
    )
    monkeypatch.setattr(
        drive_tools, "download_media_bytes", AsyncMock(return_value=b"hi")
    )

    async with Client(server) as client:
        (content,) = await client.read_resource("gdrive://files/f1")
        prompt = await client.get_prompt("review_document", {"file_id": "f1"})

    assert content.text == "hi"
    assert prompt.messages[0].content.text.endswith("hi")
    assert authenticated == [
        ("drive_file_resource", EMAIL),
        ("get_drive_file_content", EMAIL),
    ]
