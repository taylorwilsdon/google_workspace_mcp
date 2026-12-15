"""Tests for _derive_reply_all_recipients keeping display names from the original headers."""

from __future__ import annotations

from email.utils import getaddresses

from gmail.gmail_helpers import _derive_reply_all_recipients
from gmail.gmail_web_mime import format_address_list

ME = "me@example.com"


def _derive(target, to=None, cc=None, exclude=frozenset({ME})):
    return _derive_reply_all_recipients(target, set(exclude), to, cc)


def test_keeps_display_names_and_leaves_bare_addresses_bare():
    to, cc = _derive(
        {
            "from": "Alice Example <alice@example.com>",
            "to": f"Me <{ME}>, Bob Builder <bob@example.com>, carol@example.com",
        }
    )

    assert to == "Alice Example <alice@example.com>"
    assert cc == "Bob Builder <bob@example.com>, carol@example.com"


def test_quotes_names_with_commas_and_quotes():
    to, cc = _derive(
        {
            "from": '"Smith, Jane" <jane@example.com>',
            "to": f'{ME}, "Al \\"Bo\\" Cole" <al@example.com>',
        }
    )

    assert to == '"Smith, Jane" <jane@example.com>'
    assert cc == '"Al \\"Bo\\" Cole" <al@example.com>'
    # The quoting round-trips: each name parses back to one mailbox.
    assert getaddresses([to, cc]) == [
        ("Smith, Jane", "jane@example.com"),
        ('Al "Bo" Cole', "al@example.com"),
    ]


def test_keeps_non_ascii_names_and_encodes_them_on_send():
    to, cc = _derive(
        {
            "from": "José Núñez <jose@example.com>",
            "to": f"{ME}, דנה כהן <dana@example.com>",
        }
    )

    assert getaddresses([to]) == [("José Núñez", "jose@example.com")]
    assert getaddresses([cc]) == [("דנה כהן", "dana@example.com")]
    assert (
        format_address_list(to) == "=?utf-8?b?Sm9zw6kgTsO6w7Fleg==?= <jose@example.com>"
    )


def test_dedup_is_case_insensitive_and_keeps_the_first_name():
    to, cc = _derive(
        {
            "from": "Alice Example <alice@example.com>",
            "to": f"{ME}, Bob One <bob@example.com>, Alice Other <ALICE@example.com>",
            "cc": "Bob Two <Bob@Example.com>",
        },
        to="dave@example.com",
    )

    assert to == "dave@example.com"
    assert cc == "Alice Example <alice@example.com>, Bob One <bob@example.com>"


def test_excludes_self_whatever_its_name_or_case():
    to, cc = _derive(
        {
            "from": "Alice Example <alice@example.com>",
            "to": "My Name <ME@example.com>",
            "cc": "Bob Builder <bob@example.com>",
        }
    )

    assert to == "Alice Example <alice@example.com>"
    assert cc == "Bob Builder <bob@example.com>"
