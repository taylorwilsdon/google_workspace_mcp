"""Service-account mode must not request a scope that cannot work under DWD."""

import sys
import os

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

import auth.permissions as permissions
from auth.scopes import (
    DRIVE_FILE_SCOPE,
    DRIVE_READONLY_SCOPE,
    DRIVE_SCOPE,
    GMAIL_COMPOSE_SCOPE,
    GMAIL_MODIFY_SCOPE,
    GMAIL_READONLY_SCOPE,
    GMAIL_SEND_SCOPE,
)
from auth.service_decorator import _widen_scopes_for_dwd


def test_drive_file_is_widened_to_full_drive():
    assert _widen_scopes_for_dwd([DRIVE_FILE_SCOPE], "copy_drive_file") == [DRIVE_SCOPE]


def test_other_scopes_are_left_alone():
    scopes = [DRIVE_READONLY_SCOPE, "https://www.googleapis.com/auth/spreadsheets"]
    assert _widen_scopes_for_dwd(scopes, "read_sheet_values") == scopes


def test_widening_preserves_companion_scopes_and_order():
    scopes = ["https://www.googleapis.com/auth/documents", DRIVE_FILE_SCOPE]
    assert _widen_scopes_for_dwd(scopes, "import_to_google_doc") == [
        "https://www.googleapis.com/auth/documents",
        DRIVE_SCOPE,
    ]


@pytest.mark.parametrize("levels", [None, {"gmail": "drafts"}])
def test_gmail_compose_gains_readonly(monkeypatch, levels):
    monkeypatch.setattr(permissions, "_PERMISSIONS", levels)
    assert _widen_scopes_for_dwd([GMAIL_COMPOSE_SCOPE], "draft_gmail_message") == [
        GMAIL_COMPOSE_SCOPE,
        GMAIL_READONLY_SCOPE,
    ]


@pytest.mark.parametrize(
    "levels", [{"gmail": "drafts+send"}, {"drive": "full"}, {}], ids=str
)
def test_gmail_readonly_is_not_added_past_permissions(monkeypatch, levels):
    monkeypatch.setattr(permissions, "_PERMISSIONS", levels)
    assert _widen_scopes_for_dwd([GMAIL_COMPOSE_SCOPE], "draft_gmail_message") == [
        GMAIL_COMPOSE_SCOPE
    ]


@pytest.mark.parametrize(
    "scopes",
    [
        [],
        [GMAIL_SEND_SCOPE],
        [GMAIL_READONLY_SCOPE, GMAIL_COMPOSE_SCOPE],
        [GMAIL_MODIFY_SCOPE, GMAIL_COMPOSE_SCOPE],
    ],
)
def test_gmail_readonly_is_not_added_when_unneeded(monkeypatch, scopes):
    monkeypatch.setattr(permissions, "_PERMISSIONS", None)
    assert _widen_scopes_for_dwd(scopes, "tool") == scopes
