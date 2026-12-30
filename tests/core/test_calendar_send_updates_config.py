"""WORKSPACE_MCP_CALENDAR_MAX_SEND_UPDATES parsing."""

import pytest

import core.config as config

_ENV = "WORKSPACE_MCP_CALENDAR_MAX_SEND_UPDATES"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, None), ("  ", None), (" none ", "none"), ("externalOnly", "externalOnly")],
)
def test_get_calendar_max_send_updates(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: str | None
) -> None:
    if raw is None:
        monkeypatch.delenv(_ENV, raising=False)
    else:
        monkeypatch.setenv(_ENV, raw)
    assert config.get_calendar_max_send_updates() == expected


@pytest.mark.parametrize("raw", ["None", "external", "true", "0"])
def test_get_calendar_max_send_updates_rejects_invalid(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv(_ENV, raw)
    with pytest.raises(ValueError, match=_ENV):
        config.get_calendar_max_send_updates()
