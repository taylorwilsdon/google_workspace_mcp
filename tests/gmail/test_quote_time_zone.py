"""Quoted and forwarded times are shown in WORKSPACE_MCP_GMAIL_TIMEZONE when set."""

import base64
import time
from collections.abc import Iterator
from typing import Any
from unittest.mock import Mock

import pytest

from gmail.gmail_helpers import _parse_message_date
from gmail.gmail_tools import draft_gmail_message, send_gmail_message
from gmail.gmail_web_mime import format_gmail_date
from tests.gmail.test_draft_gmail_message import (
    _REPLY_TOOLS,
    _mock_gmail_service,
    _parse_raw_message,
    _reply_quote_html,
    _reply_quote_service,
    _thread_message,
    _unwrap,
)

_ENV = "WORKSPACE_MCP_GMAIL_TIMEZONE"
# 07:36 -0800 is 17:36 in Israel.
_API_STAMPED_DATE = "Sat, 28 Nov 2026 07:36:00 -0800"


_tzset = getattr(time, "tzset", lambda: None)


@pytest.fixture(autouse=True)
def _no_configured_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV, raising=False)


@pytest.fixture
def _non_utc_host() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", "America/New_York")
        _tzset()
        yield
    _tzset()


@pytest.mark.parametrize(
    ("zone", "value", "expected"),
    [
        (None, _API_STAMPED_DATE, "Sat, 28 Nov 2026 at 7:36"),
        ("Asia/Jerusalem", _API_STAMPED_DATE, "Sat, 28 Nov 2026 at 17:36"),
        ("Asia/Tokyo", "Fri, 27 Mar 2026 22:30:00 -0400", "Sat, 28 Mar 2026 at 11:30"),
        ("Asia/Tokyo", "Fri, 27 Mar 2026 22:00:00 -0000", "Sat, 28 Mar 2026 at 7:00"),
        ("UTC", "Fri, 31 Dec 9999 23:30:00 -0100", "Fri, 31 Dec 9999 at 23:30"),
    ],
    ids=["unset", "configured", "next-day", "naive-utc", "past-year-9999"],
)
@pytest.mark.usefixtures("_non_utc_host")
def test_parse_message_date_display_zone(
    monkeypatch: pytest.MonkeyPatch, zone: str | None, value: str, expected: str
) -> None:
    if zone:
        monkeypatch.setenv(_ENV, zone)
    assert format_gmail_date(_parse_message_date(value)) == expected


async def _quoted_reply(tool: Any) -> Mock:
    service = _reply_quote_service(
        {
            "messages": [
                _thread_message(
                    "<parent@example.com>",
                    from_value="Ada Lovelace <ada@example.com>",
                    date=_API_STAMPED_DATE,
                    text="Original line",
                    html="<div>Original line</div>",
                )
            ]
        }
    )
    await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Meeting tomorrow",
        body="Thanks!",
        thread_id="thread123",
        include_signature=False,
        quote_original=True,
    )
    return service


@pytest.mark.asyncio
@_REPLY_TOOLS
@pytest.mark.parametrize(
    ("zone", "time"), [(None, "7:36"), ("Asia/Jerusalem", "17:36")]
)
async def test_reply_attribution_time(
    tool: Any, zone: str | None, time: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if zone:
        monkeypatch.setenv(_ENV, zone)

    service = await _quoted_reply(tool)

    assert f"On Sat, 28 Nov 2026 at {time}, Ada Lovelace" in _reply_quote_html(
        service, tool
    )


def _forward_service() -> Mock:
    service = _mock_gmail_service()
    service.users().messages().get().execute.return_value = {
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "Subject", "value": "Original"},
                {"name": "From", "value": "Ada Lovelace <ada@example.com>"},
                {"name": "Date", "value": _API_STAMPED_DATE},
                {"name": "To", "value": "user@example.com"},
            ],
            "body": {"data": base64.urlsafe_b64encode(b"Original body").decode()},
        }
    }
    service.users().drafts().create().execute.return_value = {"id": "fwd1"}
    service.users().messages().send().execute.return_value = {"id": "sent1"}
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("zone", "time"), [(None, "7:36"), ("Asia/Jerusalem", "17:36")]
)
async def test_forward_date_line_time(
    zone: str | None, time: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if zone:
        monkeypatch.setenv(_ENV, zone)
    service = _forward_service()

    result = await _unwrap(send_gmail_message)(
        service=service,
        user_google_email="user@example.com",
        to="bob@example.com",
        forward_message_id="abc123",
    )

    raw = service.users().messages().send.call_args.kwargs["body"]["raw"]
    plain = _parse_raw_message(raw).get_body(preferencelist=("plain",)).get_content()
    assert f"Date: Sat, 28 Nov 2026 at {time}" in plain
    assert result == "Email forwarded! Message ID: sent1"


@pytest.mark.asyncio
async def test_forward_draft_date_line_uses_configured_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_ENV, "Asia/Jerusalem")
    service = _forward_service()

    result = await _unwrap(draft_gmail_message)(
        service=service,
        user_google_email="user@example.com",
        to="bob@example.com",
        forward_message_id="abc123",
    )

    raw = service.users().drafts().create.call_args.kwargs["body"]["message"]["raw"]
    plain = _parse_raw_message(raw).get_body(preferencelist=("plain",)).get_content()
    assert "Date: Sat, 28 Nov 2026 at 17:36" in plain
    assert result == "Forward draft created! Draft ID: fwd1"
