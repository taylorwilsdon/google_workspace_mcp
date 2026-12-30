"""Tests for _derive_reply_all_recipients keeping display names from the original headers."""

from __future__ import annotations

from email.message import EmailMessage
from email.utils import getaddresses
from typing import Mapping

import pytest

from core.utils import UserInputError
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


def test_decodes_an_encoded_name() -> None:
    to, _ = _derive({"from": "=?utf-8?q?N=C3=BA=C3=B1ez=2C_J?= <jose@example.com>"})

    assert to == '"Núñez, J" <jose@example.com>'
    assert format_address_list(to) == "=?utf-8?b?TsO6w7FleiwgSg==?= <jose@example.com>"


@pytest.mark.parametrize(
    "name",
    [
        "=?bogus?q?abc?=",
        "\udce9x",
        "=?é?q?a?=",
        "=?utf-8?q?=ff?=",
        "=?utf-8?b?a?=",
        "=?utf-8?q?=3D=3Futf-8=3Fq=3Fhi=3F=3D=2C_x?=",
        "=?utf-8?q?=3D=3Futf-8=3Fq=3Fhi=3F=3D?=",
    ],
)
def test_drops_a_name_that_cannot_be_decoded_or_sent(name: str) -> None:
    assert _derive({"from": f"{name} <jose@example.com>"}) == ("jose@example.com", None)


@pytest.mark.parametrize(("encoded", "decoded"), [("a", "a"), ("=C3=A9", "é")])
def test_strips_control_characters_an_encoded_name_decodes_to(
    encoded: str, decoded: str
) -> None:
    name = f"=?utf-8?q?{encoded}=00=0D=0ABcc=3A_eve=40example.com?="

    assert _derive({"from": f"{name} <jose@example.com>"}) == (
        f'"{decoded} Bcc: eve@example.com" <jose@example.com>',
        None,
    )


@pytest.mark.parametrize(
    "name", ["Ann\u2028Lee", "Ann\x0bLee", "=?utf-8?q?Ann=E2=80=A8Lee?="]
)
def test_strips_line_separators_the_attachment_builder_rejects(name: str) -> None:
    to, _ = _derive({"from": f"{name} <ann@example.com>"})
    message = EmailMessage()
    message["To"] = to

    assert message["To"] == "Ann Lee <ann@example.com>"


@pytest.mark.parametrize("name", ["Why =? now", "Why =? now ?= later"])
def test_keeps_a_name_that_only_looks_encoded(name: str) -> None:
    sender = f"{name} <alice@example.com>"
    assert _derive({"from": sender}) == (sender, None)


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


@pytest.mark.parametrize(
    "entry",
    [
        "Bob (Sales, EU) <bob@example.com>",
        "bob@example.com <bob@example.com>",
        "Bob [EXT] <bob@example.com>",
    ],
)
@pytest.mark.parametrize("field", ["to", "cc"])
def test_raises_instead_of_dropping_an_unreadable_list(field: str, entry: str) -> None:
    target = {
        "from": "Alice <alice@example.com>",
        "to": "dave@example.com",
        "cc": "erin@example.com",
        field: f"{entry}, carol@example.com",
    }

    with pytest.raises(UserInputError, match="Could not read the recipients"):
        _derive(target)
    # Explicit recipients need nothing from the original list.
    assert _derive(target, cc="carol@example.com") == (
        "Alice <alice@example.com>",
        "carol@example.com",
    )


@pytest.mark.parametrize(
    "entry",
    ["carol@example.com[", "carol@[example.com", '"C @ X" <carol@example.com['],
)
@pytest.mark.parametrize("field", ["to", "cc"])
def test_raises_when_only_part_of_a_list_can_be_read(field: str, entry: str) -> None:
    target = {"from": "alice@example.com", field: f"bob@example.com, {entry}"}

    with pytest.raises(UserInputError, match="Could not read the recipients"):
        _derive(target)


@pytest.mark.parametrize("group", ["undisclosed-recipients", '"Team @ Work"'])
@pytest.mark.parametrize("bob", ["Bob <bob@example.com>", '"B @ X" <bob@example.com>'])
def test_accepts_an_empty_group_beside_other_recipients(bob: str, group: str) -> None:
    header = f"{group}:;, {bob}"

    assert _derive({"from": "alice@example.com", "to": header}) == (
        "alice@example.com",
        bob,
    )


@pytest.mark.parametrize(
    "bob", ['"B @ X" <bob@example.com>', "bob@example.com (B @ X)"]
)
def test_accepts_an_at_sign_in_a_name_beside_an_unreadable_own_address(
    bob: str,
) -> None:
    _, cc = _derive({"from": "alice@example.com", "to": f"{bob}, {ME}["})

    assert cc == '"B @ X" <bob@example.com>'


def test_keeps_recipients_before_a_trailing_comma() -> None:
    _, cc = _derive({"from": "alice@example.com", "to": f"{ME}, bob@example.com, "})

    assert cc == "bob@example.com"


def test_keeps_the_sender_when_the_original_has_no_other_recipients() -> None:
    target = {"from": "Alice <alice@example.com>", "to": "", "cc": ""}

    assert _derive(target, to="dave@example.com") == (
        "dave@example.com",
        "Alice <alice@example.com>",
    )


def test_accepts_undisclosed_recipients() -> None:
    target = {"from": "alice@example.com", "to": "undisclosed-recipients:;"}

    assert _derive(target) == ("alice@example.com", None)


@pytest.mark.parametrize(
    "header",
    [
        f"{ME} <{ME}>",
        f"'{ME}' <{ME}>",
        f"{ME} <{ME}>, alice@example.com",
    ],
)
def test_accepts_an_unreadable_list_without_anybody_else(header: str) -> None:
    target = {"from": "Alice <alice@example.com>", "to": header}

    assert _derive(target) == ("Alice <alice@example.com>", None)


@pytest.mark.parametrize(
    "other", ["bob@example.com", f"not{ME}", f"d'{ME}", "bob @ example.com"]
)
def test_raises_when_an_unreadable_list_has_somebody_else(other: str) -> None:
    target = {"from": "alice@example.com", "to": f"{ME} <{ME}>, {other} <{other}>"}

    with pytest.raises(UserInputError, match="Could not read the recipients"):
        _derive(target)


def test_raises_when_quoted_parens_span_an_unreadable_address() -> None:
    target = {
        "from": "alice@example.com",
        "to": '"Alice (" alice@example.com, carol@example.com[, "Me )"',
    }

    with pytest.raises(UserInputError, match="Could not read the recipients"):
        _derive(target)


def test_refusal_does_not_echo_the_unreadable_header() -> None:
    target = {"from": "alice@example.com", "to": f"{ME}, bob@example.com["}

    with pytest.raises(UserInputError) as exc_info:
        _derive(target)

    assert "Could not read the recipients" in str(exc_info.value)
    assert "bob@example.com" not in str(exc_info.value)


def test_keeps_escaped_quote_and_at_sign_beside_unreadable_self() -> None:
    bob = r'"B \" ( @ X" <bob@example.com>'
    _, cc = _derive({"from": "alice@example.com", "to": f"{bob}, {ME}["})
    assert cc == bob
