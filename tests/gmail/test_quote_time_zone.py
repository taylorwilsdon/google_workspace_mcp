"""Quoted and forwarded times are shown in the account owner's time zone.

Gmail stamps API-sent mail with an offset of its own choosing, so the parent's
Date header offset is not the reader's. Gmail web shows the reader that instant
in the reader's own zone, configured here as GMAIL_TIMEZONE. Without a valid
zone the Date offset is kept and the result says how to fix it.
"""

import base64
import logging

import pytest

from gmail.gmail_tools import draft_gmail_message, send_gmail_message
from tests.gmail.test_draft_gmail_message import (
    _REPLY_TOOLS,
    _mock_gmail_service,
    _parse_raw_message,
    _reply_quote_html,
    _reply_quote_service,
    _thread_message,
    _unwrap,
)

# API-sent mail carries Gmail's own Date offset: 07:36 -0800 is 17:36 in Israel.
_API_STAMPED_THREAD = {
    "messages": [
        _thread_message(
            "<parent@example.com>",
            from_value="Ada Lovelace <ada@example.com>",
            date="Sat, 28 Nov 2026 07:36:00 -0800",
            text="Original line",
            html="<div>Original line</div>",
        )
    ]
}


@pytest.fixture(autouse=True)
def _no_configured_zone(monkeypatch):
    monkeypatch.delenv("GMAIL_TIMEZONE", raising=False)


async def _quoted_reply(tool, *, quote_original):
    service = _reply_quote_service(_API_STAMPED_THREAD)
    result = await _unwrap(tool)(
        service=service,
        user_google_email="user@example.com",
        to="ada@example.com",
        subject="Meeting tomorrow",
        body="Thanks!",
        thread_id="thread123",
        include_signature=False,
        quote_original=quote_original,
    )
    return result, service


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_reply_attribution_uses_configured_time_zone(tool, monkeypatch):
    monkeypatch.setenv("GMAIL_TIMEZONE", "Asia/Jerusalem")

    result, service = await _quoted_reply(tool, quote_original=True)

    html_body = _reply_quote_html(service, tool)
    assert "On Sat, 28 Nov 2026 at 17:36, Ada Lovelace" in html_body
    assert "time zone" not in result


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_reply_without_configured_zone_keeps_offset_and_notes(tool):
    result, service = await _quoted_reply(tool, quote_original=True)

    assert "On Sat, 28 Nov 2026 at 7:36, Ada Lovelace" in _reply_quote_html(
        service, tool
    )
    assert "sender's time zone" in result
    assert "GMAIL_TIMEZONE is not set" in result


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_reply_with_invalid_zone_keeps_offset_logs_and_notes(
    tool, monkeypatch, caplog
):
    monkeypatch.setenv("GMAIL_TIMEZONE", "Not/AZone")

    with caplog.at_level(logging.WARNING, logger="gmail.gmail_tools"):
        result, service = await _quoted_reply(tool, quote_original=True)

    assert "On Sat, 28 Nov 2026 at 7:36, Ada Lovelace" in _reply_quote_html(
        service, tool
    )
    assert "'Not/AZone' is not a recognized time zone" in result
    assert "Ignoring GMAIL_TIMEZONE='Not/AZone'" in caplog.text


@pytest.mark.asyncio
@_REPLY_TOOLS
async def test_no_note_when_nothing_is_quoted(tool):
    result, _ = await _quoted_reply(tool, quote_original=False)

    assert "time zone" not in result


def _forward_service():
    service = _mock_gmail_service()
    service.users().messages().get().execute.return_value = {
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "Subject", "value": "Original"},
                {"name": "From", "value": "Ada Lovelace <ada@example.com>"},
                {"name": "Date", "value": "Sat, 28 Nov 2026 07:36:00 -0800"},
                {"name": "To", "value": "user@example.com"},
            ],
            "body": {"data": base64.urlsafe_b64encode(b"Original body").decode()},
        }
    }
    service.users().drafts().create().execute.return_value = {"id": "fwd1"}
    service.users().messages().send().execute.return_value = {"id": "sent1"}
    return service


@pytest.mark.asyncio
async def test_forward_date_uses_configured_time_zone(monkeypatch):
    monkeypatch.setenv("GMAIL_TIMEZONE", "Asia/Jerusalem")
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


@pytest.mark.asyncio
async def test_forward_without_configured_zone_keeps_offset_and_notes():
    service = _forward_service()

    result = await _unwrap(send_gmail_message)(
        service=service,
        user_google_email="user@example.com",
        to="bob@example.com",
        forward_message_id="abc123",
    )

    raw = service.users().messages().send.call_args.kwargs["body"]["raw"]
    plain = _parse_raw_message(raw).get_body(preferencelist=("plain",)).get_content()
    assert "Date: Sat, 28 Nov 2026 at 7:36" in plain
    assert result.startswith("Email forwarded! Message ID: sent1 Note:")
    assert "GMAIL_TIMEZONE" in result


def test_zone_name_that_is_a_directory_falls_back(monkeypatch):
    import gmail.gmail_tools as gt

    def directory(_name):
        raise IsADirectoryError("Asia")

    monkeypatch.setenv("GMAIL_TIMEZONE", "Asia")
    monkeypatch.setattr(gt, "ZoneInfo", directory)

    display_tz, note = gt._resolve_display_timezone()

    assert display_tz is None
    assert "'Asia' is not a recognized time zone" in note


def test_conversion_past_year_9999_keeps_the_date_offset():
    from email.utils import parsedate_to_datetime
    from zoneinfo import ZoneInfo

    from gmail.gmail_helpers import _in_display_timezone

    dt = parsedate_to_datetime("Fri, 31 Dec 9999 23:30:00 -0100")

    assert _in_display_timezone(dt, ZoneInfo("UTC")) == dt
    assert _in_display_timezone(dt, ZoneInfo("UTC")).utcoffset() == dt.utcoffset()
