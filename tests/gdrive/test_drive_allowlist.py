"""Allowlist enforcement at the Drive sharing call sites."""

from unittest.mock import AsyncMock, Mock, patch

import pytest

from core.recipient_allowlist import (
    ALLOWLIST_ENV,
    PUBLIC_SHARING_ENV,
    RecipientNotAllowedError,
)
from gdrive.drive_tools import manage_drive_access, set_drive_file_permissions


def _unwrap(tool):
    """Unwrap a FunctionTool and its decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


@pytest.fixture
def service(monkeypatch):
    """A Drive service mock with the allowlist limited to one address."""
    monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
    monkeypatch.delenv(PUBLIC_SHARING_ENV, raising=False)
    return Mock()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"action": "grant", "share_with": "stranger@example.com"},
        {"action": "grant", "share_type": "anyone"},
        {"action": "grant_batch", "recipients": [{"email": "stranger@example.com"}]},
        {"action": "transfer_owner", "new_owner_email": "stranger@example.com"},
    ],
)
async def test_manage_drive_access_refuses_before_any_api_call(service, kwargs):
    """Unlisted grants, public grants and transfers never reach the Drive API."""
    with pytest.raises(RecipientNotAllowedError):
        await _unwrap(manage_drive_access)(
            service=service,
            user_google_email="user@example.com",
            file_id="file123",
            **kwargs,
        )
    assert service.mock_calls == []


@pytest.mark.asyncio
async def test_enabling_link_sharing_is_refused(service):
    """Turning on anyone-with-the-link sharing is refused while the allowlist is set."""
    with pytest.raises(RecipientNotAllowedError):
        await _unwrap(set_drive_file_permissions)(
            service=service,
            user_google_email="user@example.com",
            file_id="file123",
            link_sharing="reader",
        )
    assert service.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("permission_type", "allowed"),
    [("anyone", False), ("domain", False), ("user", True)],
)
async def test_raising_a_public_permission_is_refused(
    service, permission_type, allowed
):
    """Updating a public link's role is public sharing; a named user's is not."""
    permissions = service.permissions.return_value
    permissions.get.return_value.execute.return_value = {
        "role": "reader",
        "type": permission_type,
    }
    permissions.update.return_value.execute.return_value = {"type": permission_type}
    call = _unwrap(manage_drive_access)(
        service=service,
        user_google_email="user@example.com",
        file_id="file123",
        action="update",
        permission_id="perm",
        role="writer",
    )
    with patch(
        "gdrive.drive_tools.resolve_drive_item",
        AsyncMock(return_value=("file123", {"name": "f"})),
    ):
        if allowed:
            await call
            assert permissions.update.call_args.kwargs["body"] == {"role": "writer"}
        else:
            with pytest.raises(RecipientNotAllowedError):
                await call
            permissions.update.assert_not_called()
