"""Tests for naming bare recipients from the conversation's own headers."""

from __future__ import annotations

import base64
import time
from email import message_from_bytes, policy
from typing import Any
from unittest.mock import Mock

import pytest

from gmail.gmail_helpers import _fill_recipient_names
from gmail.gmail_tools import draft_gmail_message, send_gmail_message
from gmail.gmail_web_mime import format_address_list, parse_address_list

ME = "me@example.com"
ALICE = {"from": "Alice Example <alice@example.com>"}


def _unwrap(tool):
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


@pytest.mark.parametrize("field", ["from", "reply_to", "to", "cc"])
def test_fills_a_bare_address_from_each_header(field: str) -> None:
    messages = [{field: "Bob <bob@example.com>, Alice Example <alice@example.com>"}]

    assert (
        _fill_recipient_names("alice@example.com", messages)
        == "Alice Example <alice@example.com>"
    )


def test_matches_case_insensitively_and_keeps_the_callers_spelling() -> None:
    assert (
        _fill_recipient_names("Alice@Example.com", [ALICE])
        == "Alice Example <Alice@Example.com>"
    )


def test_fills_only_the_bare_addresses_of_a_list() -> None:
    value = 'alice@example.com, "Smith, Bob" <bob@example.com>, carol@example.com,'
    messages = [ALICE, {"to": "Robert <bob@example.com>"}]

    assert _fill_recipient_names(value, messages) == (
        'Alice Example <alice@example.com>, "Smith, Bob" <bob@example.com>, '
        "carol@example.com"
    )


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "carol@example.com",
        "Al <alice@example.com>",
        "alice@example.com (Al)",
        "Team: alice@example.com;",
        "Team: bob@example.com, alice@example.com;, alice@example.com",
        "Team:;, alice@example.com",
        "alice@example.com; bob@example.com",
        "alice@example.com, Bob <",
    ],
)
def test_returns_other_values_unchanged(value: str | None) -> None:
    assert _fill_recipient_names(value, [ALICE]) == value


def test_leaves_the_address_bare_without_messages() -> None:
    assert _fill_recipient_names("alice@example.com", []) == "alice@example.com"


def test_prefers_the_newest_from_name_over_names_given_by_others() -> None:
    messages = [
        {"from": "Old Alice <alice@example.com>"},
        {"from": "New Alice <alice@example.com>"},
        {"from": "bob@example.com", "to": "Not Alice <alice@example.com>"},
    ]

    assert (
        _fill_recipient_names("alice@example.com", messages)
        == "New Alice <alice@example.com>"
    )


@pytest.mark.parametrize(
    "value",
    [
        "alice@example.com,, carol@example.com",
        "alice@example.com, , carol@example.com",
        ",alice@example.com,carol@example.com,,",
    ],
)
def test_skips_empty_list_elements(value: str) -> None:
    assert (
        _fill_recipient_names(value, [ALICE])
        == "Alice Example <alice@example.com>, carol@example.com"
    )


@pytest.mark.parametrize("value", ["alice @example.com", "<alice@example.com>"])
def test_matches_the_parsed_address(value: str) -> None:
    assert _fill_recipient_names(value, [ALICE]) == "Alice Example <alice@example.com>"


@pytest.mark.parametrize(
    "template", ['"%s', "alice@example.com (%s)", "bob@[%s], alice@example.com"]
)
def test_unmatched_quotes_do_not_cause_a_slow_scan(template: str) -> None:
    value = template % ('\\"' * 20_000)
    start = time.process_time()

    assert _fill_recipient_names(value, [ALICE]) == value
    assert time.process_time() - start < 1


def test_a_newer_cc_name_beats_an_older_to_name() -> None:
    messages = [
        {"to": "Old Alice <alice@example.com>"},
        {"cc": "New Alice <alice@example.com>"},
    ]

    assert (
        _fill_recipient_names("alice@example.com", messages)
        == "New Alice <alice@example.com>"
    )


def test_an_old_from_name_beats_every_newer_other_name() -> None:
    messages = [
        {"from": "Alice Example <alice@example.com>"},
        {"reply_to": "Desk <alice@example.com>", "cc": "Al <alice@example.com>"},
    ]

    assert (
        _fill_recipient_names("alice@example.com", messages)
        == "Alice Example <alice@example.com>"
    )


@pytest.mark.parametrize(
    "entry",
    [
        '"Bob  Smith" <bob@example.com>',
        '"Smith, alice@example.com, Bob" <bob@example.com>',
        '"Bob \\"B, C\\" Smith" <bob@example.com>',
        "José Núñez <bob@example.com>",
        "=?utf-8?q?Jos=C3=A9?= <bob@example.com>",
        "=?utf-8?q?=ff?= <bob@example.com>",
    ],
)
def test_filling_one_address_keeps_the_callers_other_entries(entry: str) -> None:
    result = _fill_recipient_names(f"{entry}, alice@example.com", [ALICE])

    assert result == f"{entry}, Alice Example <alice@example.com>"
    assert (
        parse_address_list(format_address_list(result))[0]
        == (parse_address_list(entry)[0])
    )


@pytest.mark.parametrize(
    "entry",
    [
        '"Bob  Smith" <bob@example.com>',
        "=?utf-8?q?=ff?= <bob@example.com>",
        "bob@example.com (Bob)",
    ],
)
def test_leaves_the_list_alone_when_encoding_it_would_change_a_callers_name(
    entry: str,
) -> None:
    value = f"{entry}, zoe@example.com"

    assert _fill_recipient_names(value, [{"from": "Zoë <zoe@example.com>"}]) == value


@pytest.mark.parametrize("name", ["Bob\r\nX-Evil: 1", '"Bob\nSmith"', "Bob\r"])
def test_leaves_line_breaks_for_the_send_path_to_reject(name: str) -> None:
    value = f"{name} <bob@example.com>, alice@example.com"

    assert _fill_recipient_names(value, [ALICE]) == value


def test_a_malformed_header_does_not_hide_the_other_names() -> None:
    messages = [ALICE, {"from": "Broken, <", "to": '"Open <x@example.com>'}]

    assert (
        _fill_recipient_names("alice@example.com", messages)
        == "Alice Example <alice@example.com>"
    )


def test_fills_the_users_own_address_like_any_other() -> None:
    assert _fill_recipient_names(ME, [{"from": f"My Name <{ME}>"}]) == f"My Name <{ME}>"


@pytest.mark.parametrize(
    ("header_name", "filled", "on_the_wire"),
    [
        ('"Smith, Jane"', '"Smith, Jane"', '"Smith, Jane"'),
        ('"Jane \\"JJ\\" Smith"', '"Jane \\"JJ\\" Smith"', '"Jane \\"JJ\\" Smith"'),
        ("Zoë", '"Zoë"', "=?utf-8?q?Zo=C3=AB?="),
        ("=?utf-8?q?Zo=C3=AB?=", '"Zoë"', "=?utf-8?q?Zo=C3=AB?="),
    ],
)
def test_quotes_and_encodes_names(
    header_name: str, filled: str, on_the_wire: str
) -> None:
    result = _fill_recipient_names(
        "jane@example.com", [{"from": f"{header_name} <jane@example.com>"}]
    )

    assert result == f"{filled} <jane@example.com>"
    assert format_address_list(result) == f"{on_the_wire} <jane@example.com>"


@pytest.mark.parametrize(
    "name",
    [
        '"ceo@example.com"',
        '"The CEO (ceo@example.com)"',
        "=?utf-8?q?ceo=40example.com?=",
        "=?utf-8?q?A=0D=0ABcc=3A_eve=40example.com?=",
    ],
)
def test_skips_a_name_that_contains_an_address(name: str) -> None:
    messages = [{"from": f"{name} <eve@example.net>"}]

    assert _fill_recipient_names("eve@example.net", messages) == "eve@example.net"


def test_uses_another_name_when_the_from_name_is_skipped() -> None:
    messages = [
        {"from": '"eve@example.net" <eve@example.net>', "cc": "Eve <eve@example.net>"}
    ]

    assert _fill_recipient_names("eve@example.net", messages) == "Eve <eve@example.net>"


def _service(headers: dict[str, str]) -> Mock:
    message = {
        "id": "m1",
        "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": k, "value": v} for k, v in headers.items()],
            "body": {"data": base64.urlsafe_b64encode(b"Hi").decode()},
        },
    }
    service = Mock()
    users = service.users.return_value
    users.threads.return_value.get.return_value.execute.return_value = {
        "messages": [message]
    }
    users.messages.return_value.get.return_value.execute.return_value = message
    users.messages.return_value.send.return_value.execute.return_value = {"id": "s1"}
    users.drafts.return_value.create.return_value.execute.return_value = {"id": "d1"}
    users.settings.return_value.sendAs.return_value.list.return_value.execute.return_value = {
        "sendAs": [{"sendAsEmail": ME, "isPrimary": True, "isDefault": True}]
    }
    return service


async def _compose(tool: str, service: Mock, **kwargs: Any):
    """Run send or draft and return the message handed to Gmail."""
    users = service.users.return_value
    if tool == "send":
        await _unwrap(send_gmail_message)(
            service=service, user_google_email=ME, body="Hello", **kwargs
        )
        body = users.messages.return_value.send.call_args.kwargs["body"]
    else:
        await _unwrap(draft_gmail_message)(
            service=service, user_google_email=ME, body="Hello", **kwargs
        )
        body = users.drafts.return_value.create.call_args.kwargs["body"]["message"]
    return message_from_bytes(
        base64.urlsafe_b64decode(body["raw"]), policy=policy.default
    )


ATTACHMENT = {"filename": "a.txt", "content": base64.b64encode(b"a").decode()}


@pytest.mark.asyncio
@pytest.mark.parametrize("attachments", [None, [ATTACHMENT]])
@pytest.mark.parametrize("source", ["thread_id", "forward_message_id"])
@pytest.mark.parametrize("tool", ["send", "draft"])
async def test_tools_fill_to_cc_and_bcc(
    tool: str, source: str, attachments: list | None
) -> None:
    service = _service(
        {
            "Message-ID": "<m1@example.com>",
            "Subject": "Plan",
            "From": "alice@example.com",
            "Reply-To": '"Example, Alice" <alice@example.com>',
            "To": "Me <me@example.com>, Zoë <zoe@example.com>",
            "Cc": "=?utf-8?q?Dan=0D=0AX-Evil=3A_1?= <dan@example.com>",
        }
    )

    sent = await _compose(
        tool,
        service,
        to="alice@example.com",
        cc="zoe@example.com, new@example.com",
        bcc="dan@example.com",
        attachments=attachments,
        **{source: "id1"},
    )

    def pairs(header: str) -> list[tuple[str, str]]:
        return [(a.display_name, a.addr_spec) for a in sent[header].addresses]

    assert pairs("To") == [("Example, Alice", "alice@example.com")]
    assert pairs("Cc") == [("Zoë", "zoe@example.com"), ("", "new@example.com")]
    assert pairs("Bcc") == [("Dan X-Evil: 1", "dan@example.com")]
    assert sent["X-Evil"] is None

    users = service.users.return_value
    gets = users.threads.return_value.get, users.messages.return_value.get
    assert sum(get.call_count for get in gets) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["send", "draft"])
async def test_line_breaks_from_the_caller_are_still_rejected(tool: str) -> None:
    service = _service({"From": "Alice Example <alice@example.com>"})

    with pytest.raises(Exception, match="line breaks not allowed"):
        await _compose(
            tool,
            service,
            to='"Bob\nSmith" <bob@example.com>, alice@example.com',
            subject="Hi",
            thread_id="id1",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["send", "draft"])
async def test_no_thread_leaves_the_address_bare_without_a_lookup(tool: str) -> None:
    service = _service({"From": "Alice Example <alice@example.com>"})

    sent = await _compose(tool, service, to="alice@example.com", subject="Hi")

    assert sent["To"] == "alice@example.com"
    service.users.return_value.threads.return_value.get.assert_not_called()
