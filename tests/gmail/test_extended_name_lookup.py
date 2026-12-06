"""GMAIL_EXTENDED_NAME_LOOKUP gates the opt-in name scopes and People tiers."""

import base64
import importlib
from unittest.mock import Mock

import pytest

import auth.permissions as permissions
import auth.scopes as scopes
from auth.scopes import CONTACTS_OTHER_READONLY_SCOPE, DIRECTORY_READONLY_SCOPE
from core.config import is_extended_name_lookup_enabled
from gmail.gmail_tools import send_gmail_message

EXTRA = {CONTACTS_OTHER_READONLY_SCOPE, DIRECTORY_READONLY_SCOPE}


def _unwrap(tool):
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


@pytest.mark.parametrize(
    "value,expected",
    [(None, False), ("", False), ("0", False), ("1", True), (" TRUE ", True)],
)
def test_flag_parsing(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("GMAIL_EXTENDED_NAME_LOOKUP", raising=False)
    else:
        monkeypatch.setenv("GMAIL_EXTENDED_NAME_LOOKUP", value)
    assert is_extended_name_lookup_enabled() is expected


# Startup state the scope modules hold; a reload resets it to the defaults.
_SHARED_STATE = (
    (scopes, "_ENABLED_TOOLS"),
    (scopes, "_READ_ONLY_MODE"),
    (permissions, "_PERMISSIONS"),
)


class TestScopes:
    def setup_method(self):
        self._saved = [getattr(module, name) for module, name in _SHARED_STATE]

    def teardown_method(self):
        importlib.reload(scopes)
        importlib.reload(permissions)
        # Restore the tool selection and mode flags the reload reset.
        for (module, name), value in zip(_SHARED_STATE, self._saved):
            setattr(module, name, value)

    def test_default_requests_no_new_scopes(self, monkeypatch):
        monkeypatch.delenv("GMAIL_EXTENDED_NAME_LOOKUP", raising=False)
        importlib.reload(scopes)
        # contacts.other.readonly is requested by default for search_contacts
        # (source="other"); the flag adds only the directory scope.
        assert DIRECTORY_READONLY_SCOPE not in scopes.CONTACTS_SCOPES
        assert (
            DIRECTORY_READONLY_SCOPE not in scopes.TOOL_READONLY_SCOPES_MAP["contacts"]
        )

    def test_flag_on_requests_both_scopes(self, monkeypatch):
        monkeypatch.setenv("GMAIL_EXTENDED_NAME_LOOKUP", "1")
        importlib.reload(scopes)
        assert EXTRA <= set(scopes.CONTACTS_SCOPES)
        assert EXTRA <= set(scopes.TOOL_READONLY_SCOPES_MAP["contacts"])

    @pytest.mark.parametrize("flag,expected", [(None, False), ("1", True)])
    def test_permissions_contacts_readonly_follows_flag(
        self, monkeypatch, flag, expected
    ):
        if flag is None:
            monkeypatch.delenv("GMAIL_EXTENDED_NAME_LOOKUP", raising=False)
        else:
            monkeypatch.setenv("GMAIL_EXTENDED_NAME_LOOKUP", flag)
        importlib.reload(scopes)
        importlib.reload(permissions)
        for level in ("readonly", "full"):
            granted = permissions.get_scopes_for_permission("contacts", level)
            assert (DIRECTORY_READONLY_SCOPE in granted) is expected


def _gmail_service():
    service = Mock()
    service.users().messages().send().execute.return_value = {"id": "sent123"}
    service.users().settings().sendAs().list().execute.return_value = {"sendAs": []}
    return service


@pytest.mark.asyncio
async def test_flag_off_skips_other_contacts_and_directory(monkeypatch):
    monkeypatch.delenv("GMAIL_EXTENDED_NAME_LOOKUP", raising=False)
    gmail = _gmail_service()
    people = Mock()
    people.people().searchContacts().execute.return_value = {"results": []}

    result = await _unwrap(send_gmail_message)(
        service=gmail,
        people_service=people,
        user_google_email="grace@example.org",
        to="stranger@example.com",
        subject="Hello",
        body="Hi",
        include_signature=False,
    )

    people.otherContacts().search.assert_not_called()
    people.people().searchDirectoryPeople.assert_not_called()
    raw = base64.urlsafe_b64decode(
        gmail.users().messages().send.call_args.kwargs["body"]["raw"]
    ).decode()
    assert "To: stranger@example.com" in raw
    assert "could not be resolved" not in result


@pytest.mark.asyncio
async def test_flag_off_note_names_only_contacts_scope(monkeypatch):
    monkeypatch.delenv("GMAIL_EXTENDED_NAME_LOOKUP", raising=False)
    result = await _unwrap(send_gmail_message)(
        service=_gmail_service(),
        people_service=None,
        user_google_email="grace@example.org",
        to="ada@example.com",
        subject="Hello",
        body="Hi",
        include_signature=False,
    )
    assert "contacts.readonly" in result
    assert "contacts.other.readonly" not in result
    assert "directory.readonly" not in result


def test_scope_reloads_keep_the_selection_and_mode_flags(monkeypatch):
    """Reloading the scope modules in TestScopes keeps the shared state set at startup."""
    monkeypatch.setattr(scopes, "_ENABLED_TOOLS", ["gmail"])
    monkeypatch.setattr(scopes, "_READ_ONLY_MODE", True)
    monkeypatch.setattr(permissions, "_PERMISSIONS", {"gmail": "send"})

    suite = TestScopes()
    suite.setup_method()
    suite.teardown_method()

    assert importlib.import_module("auth.scopes")._ENABLED_TOOLS == ["gmail"]
    assert importlib.import_module("auth.scopes")._READ_ONLY_MODE is True
    assert importlib.import_module("auth.permissions")._PERMISSIONS == {"gmail": "send"}
