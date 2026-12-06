"""GMAIL_TIMEZONE configuration."""

import pytest

import core.config as config


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("GMAIL_TIMEZONE", raising=False)


def test_unset_returns_none():
    assert config.get_gmail_timezone() is None


def test_blank_returns_none(monkeypatch):
    monkeypatch.setenv("GMAIL_TIMEZONE", "  ")
    assert config.get_gmail_timezone() is None


def test_value_is_stripped(monkeypatch):
    monkeypatch.setenv("GMAIL_TIMEZONE", " Asia/Jerusalem ")
    assert config.get_gmail_timezone() == "Asia/Jerusalem"
