"""send_message passes markupSyntax to the Chat API only when asked to."""

from unittest.mock import Mock

import pytest

from gchat.chat_tools import send_message


def _unwrapped():
    fn = getattr(send_message, "fn", send_message)
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


async def _send(service, **kwargs):
    await _unwrapped()(
        service,
        user_google_email="test@example.com",
        message_text="| a |\n|---|",
        space_id="spaces/S",
        **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "markup, expected",
    [
        (None, {}),
        ("markdown", {"markupSyntax": "MARKUP_SYNTAX_MARKDOWN"}),
        ("chat", {"markupSyntax": "MARKUP_SYNTAX_CHAT"}),
    ],
)
async def test_create_and_edit_bodies(markup, expected):
    service = Mock()
    messages = service.spaces.return_value.messages.return_value
    messages.create.return_value.execute.return_value = {"name": "spaces/S/messages/M"}
    messages.patch.return_value.execute.return_value = {"name": "spaces/S/messages/M"}
    body = {"text": "| a |\n|---|", **expected}

    await _send(service, markup_syntax=markup)
    assert messages.create.call_args.kwargs["body"] == body

    await _send(service, markup_syntax=markup, message_name="spaces/S/messages/M")
    assert messages.patch.call_args.kwargs["body"] == body
    assert messages.patch.call_args.kwargs["updateMask"] == "text"
