"""Tests for credential store security hardening.

Covers file permissions, directory permissions, and path traversal prevention.
"""

import json
import os
import stat
from unittest.mock import MagicMock

import pytest
from google.oauth2.credentials import Credentials

from auth.credential_store import CredentialStore, LocalDirectoryCredentialStore


@pytest.fixture
def cred_store(tmp_path):
    """Create a LocalDirectoryCredentialStore with a temp base directory."""
    return LocalDirectoryCredentialStore(base_dir=str(tmp_path / "creds"))


class TestDirectoryPermissions:
    """Credential directory must be created with 0700."""

    def test_directory_created_with_0700(self, cred_store):
        """_get_credential_path creates base_dir with mode 0700."""
        cred_store._get_credential_path("test@example.com")
        mode = stat.S_IMODE(os.stat(cred_store.base_dir).st_mode)
        assert mode == 0o700, f"Expected 0700, got {oct(mode)}"


class TestFilePermissions:
    """Credential files must be written with 0600."""

    def test_credential_file_created_with_0600(self, cred_store):
        """store_credential writes JSON with mode 0600."""
        mock_creds = MagicMock()
        mock_creds.token = "tok"
        mock_creds.refresh_token = "rtok"
        mock_creds.token_uri = "https://oauth2.googleapis.com/token"
        mock_creds.client_id = "cid"
        mock_creds.client_secret = "csec"
        mock_creds.scopes = ["openid"]
        mock_creds.expiry = None

        result = cred_store.store_credential("user@example.com", mock_creds)
        assert result is True

        cred_path = os.path.join(
            cred_store.base_dir, f"user@example.com{CredentialStore.FILE_EXTENSION}"
        )
        mode = stat.S_IMODE(os.stat(cred_path).st_mode)
        assert mode == 0o600, f"Expected 0600, got {oct(mode)}"

    def test_credential_file_content_valid(self, cred_store):
        """Stored credential file contains valid JSON with expected keys."""
        mock_creds = MagicMock()
        mock_creds.token = "access_token_value"
        mock_creds.refresh_token = "refresh_token_value"
        mock_creds.token_uri = "https://oauth2.googleapis.com/token"
        mock_creds.client_id = "client_id_value"
        mock_creds.client_secret = "client_secret_value"
        mock_creds.scopes = ["openid", "email"]
        mock_creds.expiry = None

        cred_store.store_credential("user@example.com", mock_creds)

        cred_path = os.path.join(
            cred_store.base_dir, f"user@example.com{CredentialStore.FILE_EXTENSION}"
        )
        with open(cred_path) as f:
            data = json.load(f)

        assert data["token"] == "access_token_value"
        assert data["refresh_token"] == "refresh_token_value"
        assert data["client_id"] == "client_id_value"


class TestPathTraversal:
    """user_email must be sanitized before use in file paths."""

    def test_traversal_chars_sanitized(self, cred_store):
        """Path separators and traversal sequences are percent-encoded."""
        path = cred_store._get_credential_path("../../etc/evil@gmail.com")
        filename = os.path.basename(path)
        assert (
            filename
            == f"..%2F..%2Fetc%2Fevil@gmail.com{CredentialStore.FILE_EXTENSION}"
        )

    def test_slash_in_email_sanitized(self, cred_store):
        """Forward slashes in email are percent-encoded."""
        path = cred_store._get_credential_path("user/admin@gmail.com")
        filename = os.path.basename(path)
        assert filename == f"user%2Fadmin@gmail.com{CredentialStore.FILE_EXTENSION}"

    def test_backslash_in_email_sanitized(self, cred_store):
        """Backslashes in email are percent-encoded."""
        path = cred_store._get_credential_path("user\\admin@gmail.com")
        filename = os.path.basename(path)
        assert filename == f"user%5Cadmin@gmail.com{CredentialStore.FILE_EXTENSION}"

    def test_resolved_path_under_base_dir(self, cred_store):
        """Resolved path must remain within base_dir."""
        # Even after sanitization, verify the path stays under base_dir
        path = cred_store._get_credential_path("normal@gmail.com")
        resolved = os.path.realpath(path)
        assert resolved.startswith(os.path.realpath(cred_store.base_dir))

    def test_normal_email_unchanged(self, cred_store):
        """Normal email addresses pass through sanitization unchanged."""
        path = cred_store._get_credential_path("alice@example.com")
        filename = os.path.basename(path)
        assert filename == f"alice@example.com{CredentialStore.FILE_EXTENSION}"

    def test_email_with_dots_and_hyphens(self, cred_store):
        """Dots and hyphens are allowed in email addresses."""
        path = cred_store._get_credential_path("first.last-name@my-domain.co.uk")
        filename = os.path.basename(path)
        assert (
            filename
            == f"first.last-name@my-domain.co.uk{CredentialStore.FILE_EXTENSION}"
        )

    def test_null_bytes_sanitized(self, cred_store):
        """Null bytes in email are percent-encoded."""
        path = cred_store._get_credential_path("user\x00@gmail.com")
        filename = os.path.basename(path)
        assert "\x00" not in filename
        assert filename == f"user%00@gmail.com{CredentialStore.FILE_EXTENSION}"

    def test_plus_sign_prevents_collision(self, cred_store):
        """Distinct emails must not collapse to the same filename."""
        path1 = cred_store._get_credential_path("user+admin@example.com")
        path2 = cred_store._get_credential_path("user_admin@example.com")

        assert (
            os.path.basename(path1)
            == f"user%2Badmin@example.com{CredentialStore.FILE_EXTENSION}"
        )
        assert (
            os.path.basename(path2)
            == f"user_admin@example.com{CredentialStore.FILE_EXTENSION}"
        )
        assert path1 != path2

    def test_list_users_decodes_percent_encoded_email(self, cred_store):
        """User enumeration returns the original email, not the encoded key."""
        mock_creds = MagicMock()
        mock_creds.token = "tok"
        mock_creds.refresh_token = "rtok"
        mock_creds.token_uri = "https://oauth2.googleapis.com/token"
        mock_creds.client_id = "cid"
        mock_creds.client_secret = "csec"
        mock_creds.scopes = ["openid"]
        mock_creds.expiry = None

        cred_store.store_credential("user+admin@example.com", mock_creds)

        assert cred_store.list_users() == ["user+admin@example.com"]

    @pytest.mark.parametrize("newcomer", ["o'brien@corp.com", "o+brien@corp.com"])
    def test_similar_address_never_shares_a_credential(
        self, cred_store: LocalDirectoryCredentialStore, newcomer: str
    ) -> None:
        """Characters that sanitize to "_" must not resolve to the "_" user's file."""
        owner = "o_brien@corp.com"
        assert cred_store.store_credential(owner, Credentials(token="owner"))

        assert cred_store.get_credential(newcomer) is None
        assert cred_store.delete_credential(newcomer)
        assert cred_store.store_credential(newcomer, Credentials(token="newcomer"))

        assert cred_store.get_credential(owner).token == "owner"
        assert cred_store.get_credential(newcomer).token == "newcomer"

    def test_get_credential_path_normalizes_case(
        self, cred_store: LocalDirectoryCredentialStore
    ) -> None:
        """Differently capitalized spellings map to one lower-cased filename."""
        expected = f"user@example.com{CredentialStore.FILE_EXTENSION}"

        for spelling in (
            "user@example.com",
            "User@example.com",
            "USER@EXAMPLE.COM",
            "  User@Example.com  ",
        ):
            assert (
                os.path.basename(cred_store._get_credential_path(spelling)) == expected
            )

    def test_get_credential_path_finds_existing_mixed_case_file(
        self, cred_store: LocalDirectoryCredentialStore
    ) -> None:
        """Credentials stored before normalization stay readable."""
        mixed_case_path = os.path.join(
            cred_store.base_dir,
            f"User@Example.com{CredentialStore.FILE_EXTENSION}",
        )
        os.makedirs(cred_store.base_dir, exist_ok=True)
        with open(mixed_case_path, "w") as f:
            json.dump({}, f)

        assert os.path.samefile(
            cred_store._get_credential_path("user@example.com"), mixed_case_path
        )
        assert os.path.samefile(
            cred_store._get_credential_path("USER@EXAMPLE.COM"), mixed_case_path
        )

    def test_get_credential_path_prefers_normalized_over_mixed_case(
        self, cred_store: LocalDirectoryCredentialStore
    ) -> None:
        """A normalized file wins when both spellings exist on disk."""
        os.makedirs(cred_store.base_dir)
        for name in ("%C3%89@example.com", "%C3%A9@example.com"):
            with open(os.path.join(cred_store.base_dir, f"{name}.json"), "w") as f:
                json.dump({"token": name}, f)
        assert len(cred_store.list_users()) == 2

        credential = cred_store.get_credential("\u00c9@example.com")

        assert credential.token == "%C3%A9@example.com"

    def test_mixed_case_encoded_file_is_found(
        self, cred_store: LocalDirectoryCredentialStore
    ) -> None:
        """Percent-encoded characters are decoded before comparing case."""
        stored = os.path.join(cred_store.base_dir, "%C3%89mile%2BWork@Example.com.json")
        os.makedirs(cred_store.base_dir)
        with open(stored, "w") as f:
            json.dump({}, f)

        path = cred_store._get_credential_path("\u00e9mile+work@example.com")

        assert path == stored

    @pytest.mark.parametrize("target", ["missing", "/outside/missing"])
    def test_unusable_link_does_not_hide_or_keep_a_stored_file(
        self, cred_store: LocalDirectoryCredentialStore, target: str
    ) -> None:
        os.makedirs(cred_store.base_dir)
        link = os.path.join(cred_store.base_dir, "%C3%89%C3%80@example.com.json")
        stored = os.path.join(cred_store.base_dir, "%C3%89%C3%A0@example.com.json")
        os.symlink(target, link)
        with open(stored, "w") as f:
            json.dump({}, f)

        assert cred_store._get_credential_path("\u00e9\u00e0@example.com") == stored
        assert cred_store.delete_credential("\u00e9\u00e0@example.com")
        assert not os.path.exists(stored)

    @pytest.mark.parametrize(
        "name", ["%c3%89+Work@Example.com", "%20%C3%89+work@example.com%20"]
    )
    def test_stored_filename_is_used_as_it_is_on_disk(
        self, cred_store: LocalDirectoryCredentialStore, name: str
    ) -> None:
        os.makedirs(cred_store.base_dir)
        stored = os.path.join(cred_store.base_dir, f"{name}.json")
        with open(stored, "w") as f:
            json.dump({}, f)

        assert cred_store._get_credential_path("\u00e9+work@example.com") == stored

    def test_mixed_case_lookup_never_matches_a_similar_address(
        self, cred_store: LocalDirectoryCredentialStore
    ) -> None:
        assert cred_store.store_credential("O_Brien@corp.com", Credentials("owner"))

        assert cred_store.get_credential("O'Brien@corp.com") is None

    def test_unlistable_directory_only_limits_other_capitalizations(
        self,
        cred_store: LocalDirectoryCredentialStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        listdir = MagicMock(side_effect=PermissionError("not listable"))
        monkeypatch.setattr("auth.credential_store.os.listdir", listdir)
        user = "user@example.com"

        assert cred_store.get_credential(user) is None
        assert cred_store.store_credential(user, Credentials(token="token"))
        assert cred_store.get_credential(user).token == "token"
        assert not cred_store.delete_credential(user)
        assert cred_store.get_credential(user) is None

    def test_delete_removes_every_capitalization(
        self, cred_store: LocalDirectoryCredentialStore
    ) -> None:
        """A leftover spelling must not be picked up after a delete."""
        os.makedirs(cred_store.base_dir)
        for name in ("%C3%89%C3%A0@example.com", "%C3%A9%C3%A0@example.com"):
            with open(os.path.join(cred_store.base_dir, f"{name}.json"), "w") as f:
                json.dump({"token": name}, f)
        os.symlink(
            "missing",
            os.path.join(cred_store.base_dir, "%C3%89%C3%80@example.com.json"),
        )
        assert len(cred_store.list_users()) == 3

        assert cred_store.delete_credential("\u00e9\u00e0@EXAMPLE.com")

        assert cred_store.get_credential("\u00e9\u00e0@example.com") is None
        assert os.listdir(cred_store.base_dir) == []

    def test_list_users_includes_legacy_filename_variants(self, cred_store):
        """Legacy sanitized filenames remain discoverable during migration."""
        os.makedirs(cred_store.base_dir, exist_ok=True)

        encoded_path = os.path.join(
            cred_store.base_dir,
            f"user%2Badmin@example.com{CredentialStore.FILE_EXTENSION}",
        )
        legacy_path = os.path.join(
            cred_store.base_dir,
            f"user_admin@example.com{CredentialStore.FILE_EXTENSION}",
        )
        for path in (encoded_path, legacy_path):
            with open(path, "w") as f:
                json.dump({}, f)

        assert cred_store.list_users() == [
            "user+admin@example.com",
            "user_admin@example.com",
        ]
