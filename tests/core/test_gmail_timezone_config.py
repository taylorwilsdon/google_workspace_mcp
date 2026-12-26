"""WORKSPACE_MCP_GMAIL_TIMEZONE parsing."""

from zoneinfo import ZoneInfo

import pytest

import core.config as config

_ENV = "WORKSPACE_MCP_GMAIL_TIMEZONE"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, None), ("  ", None), (" Asia/Jerusalem ", ZoneInfo("Asia/Jerusalem"))],
)
def test_get_gmail_timezone(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: ZoneInfo | None
) -> None:
    if raw is None:
        monkeypatch.delenv(_ENV, raising=False)
    else:
        monkeypatch.setenv(_ENV, raw)
    assert config.get_gmail_timezone() == expected


@pytest.mark.parametrize("raw", ["Not/AZone", "Asia", "../etc/passwd", "+0200"])
def test_get_gmail_timezone_rejects_invalid(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv(_ENV, raw)
    with pytest.raises(ValueError, match=_ENV):
        config.get_gmail_timezone()


def test_get_gmail_timezone_rejects_a_zone_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def zone_directory(name: str) -> ZoneInfo:
        raise IsADirectoryError(name)

    monkeypatch.setenv(_ENV, "Asia")
    monkeypatch.setattr(config, "ZoneInfo", zone_directory)
    with pytest.raises(ValueError, match=_ENV):
        config.get_gmail_timezone()
