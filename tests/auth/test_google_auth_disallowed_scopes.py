"""Restricted modes must not use or store credentials that can write.

A token authorized earlier without --read-only/--permissions keeps its write
scopes; hiding the write tools does not make that token read-only.
"""

import pytest
from google.oauth2.credentials import Credentials

import auth.permissions as permissions_module
from auth.google_auth import (
    GoogleAuthenticationError,
    get_credentials,
    handle_auth_callback,
)
from auth.permissions import set_permissions
from auth.scopes import GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE


class _CredentialStore:
    def __init__(self, existing_credentials=None):
        self._existing_credentials = existing_credentials
        self.saved_credentials = None

    def get_credential(self, user_email):  # noqa: ARG002
        return self._existing_credentials

    def store_credential(self, user_email, credentials):  # noqa: ARG002
        self.saved_credentials = credentials
        return True


class _OAuthStore:
    def validate_and_consume_oauth_state(self, state, session_id=None):  # noqa: ARG002
        return {"session_id": None, "code_verifier": "verifier"}

    def store_session(self, **kwargs):  # noqa: ARG002
        raise AssertionError("a rejected credential must not reach the session store")


class _McpSessionStore:
    def __init__(self, session_credentials):
        self._session_credentials = session_credentials

    def get_user_by_mcp_session(self, mcp_session_id):  # noqa: ARG002
        return "user@example.com"

    def get_credentials_by_mcp_session(self, mcp_session_id):  # noqa: ARG002
        return self._session_credentials


class _Flow:
    def __init__(self, credentials):
        self.credentials = credentials

    def fetch_token(self, authorization_response):  # noqa: ARG002
        return None


def _credentials(scopes, granted_scopes=None):
    return Credentials(
        token="access-token",
        refresh_token="refresh-token",
        token_uri="https://oauth2.googleapis.com/token",
        client_id="client-id",
        client_secret="client-secret",
        scopes=scopes,
        granted_scopes=granted_scopes,
    )


@pytest.fixture
def gmail_read_only_permissions():
    set_permissions({"gmail": "readonly"})
    yield
    permissions_module._PERMISSIONS = None


@pytest.fixture
def credential_store_with(monkeypatch):
    def install(credentials):
        store = _CredentialStore(existing_credentials=credentials)
        monkeypatch.delenv("MCP_SINGLE_USER_MODE", raising=False)
        monkeypatch.setattr("auth.google_auth.get_credential_store", lambda: store)
        monkeypatch.setattr("auth.google_auth.is_stateless_mode", lambda: False)
        return store

    return install


@pytest.fixture
def mcp_session_with(monkeypatch, credential_store_with):
    """OAuth 2.1 session credentials, with an empty credential store behind them."""

    def install(session_credentials):
        credential_store_with(None)
        monkeypatch.setattr(
            "auth.google_auth.get_oauth21_session_store",
            lambda: _McpSessionStore(session_credentials),
        )

    return install


@pytest.mark.usefixtures("gmail_read_only_permissions")
def test_get_credentials_rejects_stored_write_scopes(credential_store_with):
    credential_store_with(_credentials([GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE]))

    result = get_credentials(
        user_google_email="user@example.com",
        required_scopes=[GMAIL_READONLY_SCOPE],
    )

    assert result is None


@pytest.mark.usefixtures("gmail_read_only_permissions")
def test_get_credentials_accepts_allowed_scopes(credential_store_with):
    stored = _credentials([GMAIL_READONLY_SCOPE])
    credential_store_with(stored)

    result = get_credentials(
        user_google_email="user@example.com",
        required_scopes=[GMAIL_READONLY_SCOPE],
    )

    assert result is stored


def test_get_credentials_ignores_extra_scopes_in_full_mode(credential_store_with):
    stored = _credentials([GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE])
    credential_store_with(stored)

    result = get_credentials(
        user_google_email="user@example.com",
        required_scopes=[GMAIL_READONLY_SCOPE],
    )

    assert result is stored


@pytest.mark.usefixtures("gmail_read_only_permissions")
def test_get_credentials_rejects_session_write_scopes(mcp_session_with):
    mcp_session_with(_credentials([GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE]))

    result = get_credentials(
        user_google_email="user@example.com",
        required_scopes=[GMAIL_READONLY_SCOPE],
        session_id="mcp-session",
    )

    assert result is None


@pytest.mark.usefixtures("gmail_read_only_permissions")
def test_get_credentials_accepts_session_allowed_scopes(mcp_session_with):
    """Only the session branch can return these: the credential store is empty."""
    session_credentials = _credentials([GMAIL_READONLY_SCOPE])
    mcp_session_with(session_credentials)

    result = get_credentials(
        user_google_email="user@example.com",
        required_scopes=[GMAIL_READONLY_SCOPE],
        session_id="mcp-session",
    )

    assert result is session_credentials


@pytest.mark.asyncio
@pytest.mark.usefixtures("gmail_read_only_permissions")
async def test_callback_refuses_to_store_granted_write_scopes(
    monkeypatch, credential_store_with
):
    """If Google ever returns more than the mode allows, the token is not stored."""
    store = credential_store_with(None)
    callback_credentials = _credentials(
        [GMAIL_READONLY_SCOPE],
        granted_scopes=[GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE],
    )
    monkeypatch.setattr(
        "auth.google_auth.create_oauth_flow",
        lambda **kwargs: _Flow(callback_credentials),  # noqa: ARG005
    )
    monkeypatch.setattr("auth.google_auth.get_oauth21_session_store", _OAuthStore)
    # Keeps a regression offline: without the check the callback goes on to these.
    monkeypatch.setattr(
        "auth.google_auth.get_user_info",
        lambda credentials: {"email": "user@example.com"},  # noqa: ARG005
    )
    monkeypatch.setattr(
        "auth.google_auth.save_credentials_to_session", lambda *args: None
    )

    with pytest.raises(GoogleAuthenticationError, match="myaccount.google.com"):
        await handle_auth_callback(
            scopes=[GMAIL_READONLY_SCOPE],
            authorization_response="http://localhost:8000/oauth2callback?state=abc&code=code",
            redirect_uri="http://localhost:8000/oauth2callback",
        )

    assert store.saved_credentials is None
