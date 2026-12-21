"""Tests for _derive_reply_all_recipients keeping display names from the original headers."""

from __future__ import annotations

from email.utils import getaddresses
from typing import Mapping

from gmail.gmail_helpers import _derive_reply_all_recipients
from gmail.gmail_web_mime import format_address_list

ME = "me@example.com"


def _derive(
    target: Mapping[str, str],
    to: str | None = None,
    cc: str | None = None,
    exclude: frozenset[str] = frozenset({ME}),
) -> tuple[str | None, str | None]:
    return _derive_reply_all_recipients(target, set(exclude), to, cc)


def test_keeps_display_names_and_leaves_bare_addresses_bare() -> None:
    to, cc = _derive(
        {
            "from": "Alice Example <alice@example.com>",
            "to": f"Me <{ME}>, Bob Builder <bob@example.com>, carol@example.com",
        }
    )

    assert to == "Alice Example <alice@example.com>"
    assert cc == "Bob Builder <bob@example.com>, carol@example.com"


def test_leaves_non_ascii_addresses_bare() -> None:
    to, cc = _derive({"from": "hans@münchen.de", "cc": "Eva <eva@münchen.de>"})

    assert to == "hans@münchen.de"
    assert cc == "eva@münchen.de"
    assert format_address_list(cc) == cc


def test_drops_a_name_with_a_raw_encoded_word() -> None:
    assert _derive({"from": "=?utf-8?q?Jos=C3=A9?= (Ops) <jose@example.com>"}) == (
        "jose@example.com",
        None,
    )


def test_keeps_a_name_that_only_looks_encoded() -> None:
    assert _derive({"from": "Why =? now <alice@example.com>"}) == (
        "Why =? now <alice@example.com>",
        None,
    )


def test_quotes_names_with_commas_and_quotes() -> None:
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


def test_escapes_quotes_and_backslashes_in_non_ascii_names() -> None:
    to, cc = _derive(
        {
            "from": '"Zoë \\"Zo\\" Smith" <zoe@example.com>',
            "to": f'{ME}, "Núñez, José \\\\ Pepe" <jose@example.com>',
        }
    )

    assert to == '"Zoë \\"Zo\\" Smith" <zoe@example.com>'
    assert cc == '"Núñez, José \\\\ Pepe" <jose@example.com>'
    assert getaddresses([to, cc]) == [
        ('Zoë "Zo" Smith', "zoe@example.com"),
        ("Núñez, José \\ Pepe", "jose@example.com"),
    ]


def test_keeps_non_ascii_names_and_encodes_them_on_send() -> None:
    to, cc = _derive(
        {
            "from": "José Núñez <jose@example.com>",
            "to": f"{ME}, דנה כהן <dana@example.com>",
        }
    )

    assert to and cc
    assert getaddresses([to]) == [("José Núñez", "jose@example.com")]
    assert getaddresses([cc]) == [("דנה כהן", "dana@example.com")]
    assert (
        format_address_list(to) == "=?utf-8?b?Sm9zw6kgTsO6w7Fleg==?= <jose@example.com>"
    )


def test_dedup_is_case_insensitive_and_keeps_the_first_name() -> None:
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


def test_excludes_self_whatever_its_name_or_case() -> None:
    to, cc = _derive(
        {
            "from": "Alice Example <alice@example.com>",
            "to": "My Name <ME@example.com>",
            "cc": "Bob Builder <bob@example.com>",
        }
    )

    assert to == "Alice Example <alice@example.com>"
    assert cc == "Bob Builder <bob@example.com>"
