"""Tests for the outbound recipient allowlist in core/recipient_allowlist.py."""

from email.message import EmailMessage
from email.policy import SMTP
from email.utils import getaddresses

import pytest

from core.recipient_allowlist import (
    ALLOWLIST_ENV,
    PUBLIC_SHARING_ENV,
    AllowSpec,
    RecipientNotAllowedError,
    allowlist_active,
    enforce_drive_access,
    enforce_event_attendees,
    enforce_public_sharing,
    enforce_recipients,
    get_allow_public_sharing,
    get_recipient_allowlist,
    validate_recipient_policy_settings,
)


class TestAllowlistActive:
    def test_inactive_when_env_absent(self, monkeypatch):
        """Unset env var means the feature is off."""
        monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
        assert allowlist_active() is False

    def test_active_when_env_set(self, monkeypatch):
        """Any value, even a list, engages enforcement."""
        monkeypatch.setenv(ALLOWLIST_ENV, "a@b.com")
        assert allowlist_active() is True

    def test_active_when_env_empty(self, monkeypatch):
        """An empty value still counts as opted in (fail-closed)."""
        monkeypatch.setenv(ALLOWLIST_ENV, "")
        assert allowlist_active() is True


class TestEnforceRecipients:
    def test_noop_when_env_absent(self, monkeypatch):
        """With no allowlist configured, any recipient passes."""
        monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
        enforce_recipients(["anyone@example.com"], "send")

    def test_empty_env_blocks_all(self, monkeypatch):
        """An empty allowlist refuses every recipient."""
        monkeypatch.setenv(ALLOWLIST_ENV, "")
        with pytest.raises(RecipientNotAllowedError):
            enforce_recipients(["anyone@example.com"], "send")

    def test_wildcard_allows_any(self, monkeypatch):
        """The '*' wildcard lifts the restriction explicitly."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*")
        enforce_recipients(["anyone@example.com"], "send")

    def test_listed_address_allowed(self, monkeypatch):
        """A listed address passes."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com, dad@example.com")
        enforce_recipients(["mum@example.com"], "send")

    def test_unlisted_address_refused(self, monkeypatch):
        """An unlisted address is refused, naming the address and operation."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        with pytest.raises(RecipientNotAllowedError) as exc:
            enforce_recipients(["stranger@example.com"], "send")
        # The refusal names the offending address and the operation so the
        # agent can relay it.
        assert "stranger@example.com" in str(exc.value)
        assert "send" in str(exc.value)

    def test_one_bad_recipient_blocks_whole_send(self, monkeypatch):
        """A single unlisted recipient blocks the whole operation."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        with pytest.raises(RecipientNotAllowedError):
            enforce_recipients(["mum@example.com", "stranger@example.com"], "send")

    def test_case_insensitive(self, monkeypatch):
        """Addresses match regardless of case."""
        monkeypatch.setenv(ALLOWLIST_ENV, "Mum@Example.COM")
        enforce_recipients(["mum@example.com"], "send")

    def test_name_addr_form(self, monkeypatch):
        """'Name <addr>' forms are reduced to the bare address."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        enforce_recipients(["Mum Person <mum@example.com>"], "send")

    def test_comma_separated_string_value(self, monkeypatch):
        """Comma-separated strings are split and each address checked."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com,dad@example.com")
        enforce_recipients(["mum@example.com, dad@example.com"], "send")
        with pytest.raises(RecipientNotAllowedError):
            enforce_recipients(["mum@example.com, stranger@example.com"], "send")

    def test_none_entries_skipped(self, monkeypatch):
        """None entries (e.g. an unset cc/bcc) are ignored."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        enforce_recipients(["mum@example.com", None, None], "send")

    def test_attendee_dicts(self, monkeypatch):
        """Calendar attendee dicts are checked by their 'email' key."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        enforce_recipients([{"email": "mum@example.com"}], "create_event")
        with pytest.raises(RecipientNotAllowedError):
            enforce_recipients([{"email": "stranger@example.com"}], "create_event")

    def test_no_recipients_is_allowed(self, monkeypatch):
        """An operation with no recipients is not outbound and always passes."""
        # e.g. a calendar event with no attendees while the list is empty
        monkeypatch.setenv(ALLOWLIST_ENV, "")
        enforce_recipients([], "create_event")
        enforce_recipients([None, None], "create_event")


class TestDomainWildcards:
    """``*@domain`` entries allow every address at that domain."""

    def test_domain_wildcard_allows_any_address_there(self, monkeypatch):
        """Any local part at an allowlisted domain passes."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@mycompany.com")
        enforce_recipients(["anyone@mycompany.com"], "send")
        enforce_recipients(["someone.else+tag@mycompany.com"], "send")

    def test_domain_wildcard_refuses_other_domains(self, monkeypatch):
        """A wildcard for one domain does not cover another."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@mycompany.com")
        with pytest.raises(RecipientNotAllowedError, match="stranger@example.com"):
            enforce_recipients(["stranger@example.com"], "send")

    def test_at_prefix_shorthand(self, monkeypatch):
        """``@domain`` is accepted as shorthand for ``*@domain``."""
        monkeypatch.setenv(ALLOWLIST_ENV, "@mycompany.com")
        enforce_recipients(["anyone@mycompany.com"], "send")
        with pytest.raises(RecipientNotAllowedError):
            enforce_recipients(["anyone@example.com"], "send")

    def test_subdomains_are_not_covered(self, monkeypatch):
        """Domain matching is exact: a subdomain needs its own entry."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@mycompany.com")
        with pytest.raises(RecipientNotAllowedError):
            enforce_recipients(["user@mail.mycompany.com"], "send")
        monkeypatch.setenv(ALLOWLIST_ENV, "*@mycompany.com,*@mail.mycompany.com")
        enforce_recipients(["user@mail.mycompany.com"], "send")

    def test_mixes_with_exact_addresses(self, monkeypatch):
        """The two entry forms coexist in one list."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@mycompany.com, accountant@example.org")
        enforce_recipients(["dev@mycompany.com"], "send")
        enforce_recipients(["accountant@example.org"], "send")
        with pytest.raises(RecipientNotAllowedError, match="other@example.org"):
            enforce_recipients(["other@example.org"], "send")

    def test_case_insensitive(self, monkeypatch):
        """Domain wildcards match regardless of case, both sides."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@MyCompany.COM")
        enforce_recipients(["Someone@MYCOMPANY.com"], "send")

    def test_name_addr_form_against_wildcard(self, monkeypatch):
        """``Name <addr>`` is reduced before the domain is compared."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@mycompany.com")
        enforce_recipients(["Dev Person <dev@mycompany.com>"], "send")

    def test_malformed_entry_refuses_at_runtime(self, monkeypatch):
        """A malformed entry (no '@') refuses rather than widening."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mycompany.com")
        with pytest.raises(ValueError, match="mycompany.com"):
            enforce_recipients(["anyone@mycompany.com"], "send")

    def test_star_alone_still_means_everything(self, monkeypatch):
        """The bare '*' wildcard is unchanged by domain support."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*")
        enforce_recipients(["anyone@anywhere.example"], "send")

    def test_applies_to_calendar_attendees(self, monkeypatch):
        """Domain wildcards work wherever enforce_recipients is used."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@mycompany.com")
        enforce_event_attendees([{"email": "colleague@mycompany.com"}], "create_event")
        with pytest.raises(RecipientNotAllowedError):
            enforce_event_attendees([{"email": "outsider@example.com"}], "create_event")

    def test_applies_to_drive_grants(self, monkeypatch):
        """A user/group grant to an allowlisted domain passes."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@mycompany.com")
        enforce_drive_access(
            "grant", share_type="user", share_with="colleague@mycompany.com"
        )
        with pytest.raises(RecipientNotAllowedError):
            enforce_drive_access(
                "grant", share_type="user", share_with="outsider@example.com"
            )

    def test_drive_domain_grant_still_needs_public_sharing(self, monkeypatch):
        """Deliberate asymmetry: emailing a domain != exposing a file to it."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@mycompany.com")
        monkeypatch.delenv(PUBLIC_SHARING_ENV, raising=False)
        with pytest.raises(RecipientNotAllowedError):
            enforce_drive_access("grant", share_type="domain")


class TestEnforcePublicSharing:
    def test_noop_when_allowlist_inactive(self, monkeypatch):
        """Public sharing is untouched when the allowlist is off."""
        monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
        monkeypatch.delenv(PUBLIC_SHARING_ENV, raising=False)
        enforce_public_sharing("set_drive_file_permissions")

    def test_blocked_when_allowlist_active(self, monkeypatch):
        """Public sharing is blocked by default while the allowlist is active."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        monkeypatch.delenv(PUBLIC_SHARING_ENV, raising=False)
        with pytest.raises(RecipientNotAllowedError):
            enforce_public_sharing("set_drive_file_permissions")

    def test_explicit_override_allows(self, monkeypatch):
        """The public-sharing override set to true permits public sharing."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        monkeypatch.setenv(PUBLIC_SHARING_ENV, "true")
        enforce_public_sharing("set_drive_file_permissions")

    def test_falsey_override_still_blocks(self, monkeypatch):
        """A falsey override value does not unlock public sharing."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        monkeypatch.setenv(PUBLIC_SHARING_ENV, "false")
        with pytest.raises(RecipientNotAllowedError):
            enforce_public_sharing("set_drive_file_permissions")


class TestEnforceDriveAccess:
    def test_noop_when_inactive(self, monkeypatch):
        """No Drive action is gated when the allowlist is off."""
        monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
        enforce_drive_access("grant", share_type="anyone")
        enforce_drive_access("transfer_owner", new_owner_email="x@example.com")

    def test_grant_listed_user_allowed(self, monkeypatch):
        """A user grant to a listed address passes."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        enforce_drive_access("grant", share_type="user", share_with="mum@example.com")

    def test_grant_unlisted_group_refused(self, monkeypatch):
        """A group grant to an unlisted address is refused."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        with pytest.raises(RecipientNotAllowedError):
            enforce_drive_access(
                "grant", share_type="group", share_with="team@example.com"
            )

    def test_domain_or_anyone_grant_is_public_sharing(self, monkeypatch):
        """Domain and anyone grants fall under the public-sharing gate."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        monkeypatch.delenv(PUBLIC_SHARING_ENV, raising=False)
        for share_type in ("domain", "anyone"):
            with pytest.raises(RecipientNotAllowedError):
                enforce_drive_access("grant", share_type=share_type)
        monkeypatch.setenv(PUBLIC_SHARING_ENV, "true")
        enforce_drive_access("grant", share_type="anyone")

    def test_grant_batch_checks_every_entry(self, monkeypatch):
        """Every grant_batch entry is checked; domain entries count as public."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        enforce_drive_access("grant_batch", recipients=[{"email": "mum@example.com"}])
        with pytest.raises(RecipientNotAllowedError):
            enforce_drive_access(
                "grant_batch",
                recipients=[{"email": "mum@example.com"}, {"email": "x@example.com"}],
            )
        with pytest.raises(RecipientNotAllowedError):
            enforce_drive_access(
                "grant_batch",
                recipients=[{"share_type": "domain", "domain": "example.com"}],
            )

    def test_transfer_owner_unlisted_refused(self, monkeypatch):
        """Ownership transfer to an unlisted address is refused."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        with pytest.raises(RecipientNotAllowedError):
            enforce_drive_access("transfer_owner", new_owner_email="x@example.com")

    def test_update_and_revoke_never_gated(self, monkeypatch):
        """update and revoke act on existing grants and are never gated."""
        monkeypatch.setenv(ALLOWLIST_ENV, "")
        enforce_drive_access("update", share_with="x@example.com")
        enforce_drive_access("revoke", share_with="x@example.com")

    def test_grant_batch_routes_by_share_type(self, monkeypatch):
        """Batch entries route by their own share_type, not by email presence."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        monkeypatch.delenv(PUBLIC_SHARING_ENV, raising=False)
        enforce_drive_access(
            "grant_batch",
            recipients=[{"share_type": "group", "email": "mum@example.com"}],
        )
        # A listed email does not make an "anyone"/"domain" grant private.
        for entry in (
            {"share_type": "anyone", "email": "mum@example.com"},
            {"share_type": "domain", "domain": "example.com"},
        ):
            with pytest.raises(RecipientNotAllowedError):
                enforce_drive_access("grant_batch", recipients=[entry])


class TestEnforceEventAttendees:
    def test_skips_own_address_and_resources(self, monkeypatch):
        """The account's own address and room resources are not third parties."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        enforce_event_attendees(
            [
                {"email": "Me@Example.com", "self": True},
                {"email": "room@resource.calendar.google.com", "resource": True},
                {"email": "mum@example.com"},
            ],
            "modify_event",
            self_email="me@example.com",
        )

    def test_caller_flags_are_not_trusted(self, monkeypatch):
        """A self/resource flag on an unlisted address does not exempt it."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        for entry in (
            {"email": "x@example.com", "self": True},
            {"email": "x@example.com", "resource": True},
        ):
            with pytest.raises(RecipientNotAllowedError, match="x@example.com"):
                enforce_event_attendees(
                    [entry], "modify_event", self_email="me@example.com"
                )

    def test_without_self_email_only_resources_are_exempt(self, monkeypatch):
        """With no self_email, an own-address claim is just another attendee."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        enforce_event_attendees(["room@resource.calendar.google.com"], "create_event")
        with pytest.raises(RecipientNotAllowedError):
            enforce_event_attendees(
                [{"email": "me@example.com", "self": True}], "create_event"
            )

    def test_unlisted_third_party_refused(self, monkeypatch):
        """An unlisted third-party attendee is refused."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        with pytest.raises(RecipientNotAllowedError, match="x@example.com"):
            enforce_event_attendees(
                [{"email": "me@example.com"}, {"email": "x@example.com"}],
                "modify_event",
                self_email="me@example.com",
            )

    def test_accepts_strings_and_none(self, monkeypatch):
        """Accepts None, plain strings and 'Name <addr>' forms."""
        monkeypatch.setenv(ALLOWLIST_ENV, "mum@example.com")
        enforce_event_attendees(None, "create_event")
        enforce_event_attendees(["Mum <mum@example.com>"], "create_event")
        with pytest.raises(RecipientNotAllowedError):
            enforce_event_attendees(["x@example.com"], "create_event")


class TestSettingsParsers:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, None),
            ("*", None),
            (" * ", None),
            ("", AllowSpec(frozenset(), frozenset())),
            (
                "Mum@Example.com, *@Corp.com,@other.org,",
                AllowSpec(
                    frozenset({"mum@example.com"}),
                    frozenset({"corp.com", "other.org"}),
                ),
            ),
        ],
    )
    def test_allowlist_parses(self, monkeypatch, raw, expected):
        """Unset and '*' are unrestricted; entries split into exact and domain sets."""
        if raw is None:
            monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
        else:
            monkeypatch.setenv(ALLOWLIST_ENV, raw)
        assert get_recipient_allowlist() == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "mycompany.com",
            "*@",
            "@",
            "mum@",
            "a@b.com,x",
            "*@*.x.com",
            "Bob <a@x.com>",
            "a*@x.com",
            "*@x.com>",
            "*@x .com",
            "a@b@c.com",
            "=?x@c.com",
        ],
    )
    def test_malformed_allowlist_fails_startup(self, monkeypatch, raw):
        """A malformed entry raises so the server refuses to start."""
        monkeypatch.setenv(ALLOWLIST_ENV, raw)
        monkeypatch.delenv(PUBLIC_SHARING_ENV, raising=False)
        with pytest.raises(ValueError, match=ALLOWLIST_ENV):
            validate_recipient_policy_settings()

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [(None, False), ("", False), ("false", False), (" TRUE ", True)],
    )
    def test_public_sharing_parses(self, monkeypatch, raw, expected):
        """Only true enables public sharing; unset and false leave it off."""
        if raw is None:
            monkeypatch.delenv(PUBLIC_SHARING_ENV, raising=False)
        else:
            monkeypatch.setenv(PUBLIC_SHARING_ENV, raw)
        assert get_allow_public_sharing() is expected

    @pytest.mark.parametrize("raw", ["yes", "1", "treu"])
    def test_invalid_public_sharing_fails_startup(self, monkeypatch, raw):
        """An unrecognized override value raises so the server refuses to start."""
        monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
        monkeypatch.setenv(PUBLIC_SHARING_ENV, raw)
        with pytest.raises(ValueError, match=PUBLIC_SHARING_ENV):
            validate_recipient_policy_settings()


class TestUnparseableRecipients:
    @pytest.mark.parametrize(
        "value",
        [
            "evil@x.com;",
            "ok@allowed.com, evil@x.com[",
            "<ok@allowed.com>,evil@x.com\t[",
            '"<evil@x.com>ok@allowed.com"',
            '"evil@x.com" ok@allowed.com',
            "undisclosed:a@allowed.com;evil@x.com;",
            "=?utf-8?q?ok?=@allowed.com",
            "\\=?utf-8?q?evil=40x=2Ecom=2C?= <ok@allowed.com>",
        ],
    )
    def test_unparseable_entry_is_refused(self, monkeypatch, value):
        """One unreadable entry refuses the whole value, even beside an allowed one."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@allowed.com")
        with pytest.raises(RecipientNotAllowedError, match="could not parse"):
            enforce_recipients([value], "send")
        with pytest.raises(RecipientNotAllowedError, match="could not parse"):
            enforce_event_attendees([value], "create_event")

    @pytest.mark.parametrize(
        "value",
        [
            "=?utf-8?b?ZXZpbEB4LmNvbSw=?= ok@allowed.com",
            '=?utf-8?q?=22?= <ok@allowed.com>, "evil@x.com," <ok@allowed.com>, '
            '" ok@allowed.com',
            '"é@," <ok@allowed.com>, =?utf-8?b?ZXZpbEB4LmNvbSw=?= ok@allowed.com',
        ],
    )
    def test_encoded_name_cannot_become_a_recipient(self, monkeypatch, value):
        """A name that decodes to another address when written is refused."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@allowed.com")
        with pytest.raises(RecipientNotAllowedError):
            enforce_recipients([value], "send")

    @pytest.mark.parametrize(
        "value",
        [
            "=?utf-8?q?evil=40x=2Ecom=2C?= <ok@allowed.com>",
            '"é@," <ok@allowed.com>, =?utf-8?q?evil=40x=2Ecom=2C?= <ok@allowed.com>',
        ],
    )
    def test_encoded_name_is_refused_or_written_intact(self, monkeypatch, value):
        """Python patch releases differ on whether writing decodes these names."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@allowed.com")
        message = EmailMessage(policy=SMTP)
        message["To"] = value
        written = message.as_string().partition(":")[2].replace("\r\n", "")
        recipients = {address for _, address in getaddresses([written])}
        if recipients == {"ok@allowed.com"}:
            enforce_recipients([value], "send")
        else:
            with pytest.raises(RecipientNotAllowedError):
                enforce_recipients([value], "send")

    @pytest.mark.parametrize(
        "value",
        [
            "Jürgen <ok@allowed.com>",
            "=?utf-8?q?J=C3=BCrgen?= <ok@allowed.com>",
            '"Doe, John" <ok@allowed.com>',
            '"Müller, Jürgen" <ok@allowed.com>',
            "sales?@allowed.com",
            "sales*@allowed.com",
            ", ".join(f"Person {i} <p{i}@allowed.com>" for i in range(40)),
        ],
    )
    def test_ordinary_names_are_accepted(self, monkeypatch, value):
        """Non-ASCII, encoded and quoted names and folded lists still pass."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@allowed.com")
        enforce_recipients([value], "send")

    @pytest.mark.parametrize("value", ["evil@x.com,", "Evil <evil@x.com>, "])
    def test_trailing_comma_does_not_hide_a_recipient(self, monkeypatch, value):
        """The address before a trailing comma is still checked."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@allowed.com")
        with pytest.raises(RecipientNotAllowedError, match="evil@x.com"):
            enforce_recipients([value], "send")

    def test_long_unparseable_value_is_refused_quickly(self, monkeypatch):
        """A long value without a domain does not trigger regex backtracking."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@allowed.com")
        with pytest.raises(RecipientNotAllowedError, match="could not parse"):
            enforce_recipients(["a?" * 5000], "send")

    def test_trailing_comma_keeps_an_allowed_recipient(self, monkeypatch):
        """A trailing comma after an allowed address is not a refusal."""
        monkeypatch.setenv(ALLOWLIST_ENV, "*@allowed.com")
        enforce_recipients(["ok@allowed.com, "], "send")

    @pytest.mark.parametrize("raw", [None, "*"])
    def test_unparseable_value_ignored_when_unrestricted(self, monkeypatch, raw):
        """With no restriction in force, nothing is parsed or refused."""
        if raw is None:
            monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
        else:
            monkeypatch.setenv(ALLOWLIST_ENV, raw)
        enforce_recipients(["evil@x.com,"], "send")
        enforce_event_attendees(["evil@x.com,"], "create_event")
