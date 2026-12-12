"""Tests for core.completions routing of MCP completion/complete requests."""

from unittest.mock import AsyncMock

import pytest
from fastmcp import Client

import core.completions as completions
from core.server import server


@pytest.fixture
def authenticate(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """An empty completer registry, with authentication stubbed out."""
    monkeypatch.setattr(completions, "_completers", {})
    monkeypatch.setattr(completions, "is_component_available", lambda *_: True)
    authenticate = AsyncMock()
    monkeypatch.setattr(completions.auth_info_middleware, "authenticate", authenticate)
    return authenticate


async def _complete(ref: dict, name: str, value: str, **context: str) -> list[str]:
    async with Client(server) as client:
        result = await client.complete(
            ref, {"name": name, "value": value}, context_arguments=context or None
        )
    return result.values


@pytest.mark.asyncio
async def test_routes_by_reference_and_argument_after_authenticating(authenticate):
    calls = []

    async def completer(value, arguments):
        calls.append((value, arguments))
        return [f"id-{n}" for n in range(30)]

    completions.register_completer(
        ["test://items/{item_id}", "test_prompt"], "item_id", completer
    )

    template_values = await _complete(
        {"type": "ref/resource", "uri": "test://items/{item_id}"}, "item_id", "ab"
    )
    prompt_values = await _complete(
        {"type": "ref/prompt", "name": "test_prompt"}, "item_id", "", other="x"
    )

    assert template_values == [f"id-{n}" for n in range(20)]
    assert prompt_values == template_values
    assert calls == [("ab", {}), ("", {"other": "x"})]
    assert authenticate.await_count == 2


@pytest.mark.asyncio
async def test_unknown_reference_or_argument_completes_to_nothing(authenticate):
    completions.register_completer(["test_prompt"], "item_id", AsyncMock())

    assert await _complete({"type": "ref/prompt", "name": "other"}, "item_id", "") == []
    assert await _complete({"type": "ref/prompt", "name": "test_prompt"}, "x", "") == []
    authenticate.assert_not_awaited()


@pytest.mark.asyncio
async def test_failing_completer_completes_to_nothing(authenticate):
    completer = AsyncMock(side_effect=RuntimeError("Google API down"))
    completions.register_completer(["test_prompt"], "item_id", completer)

    assert (
        await _complete({"type": "ref/prompt", "name": "test_prompt"}, "item_id", "")
        == []
    )
    completer.assert_awaited_once()


@pytest.mark.asyncio
async def test_unavailable_reference_completes_to_nothing(authenticate, monkeypatch):
    """A template or prompt filtered out with its backing tool gives no hints."""
    availability = []

    def unavailable(_server, kind, name, _allowed):
        availability.append((kind, name))
        return False

    monkeypatch.setattr(completions, "is_component_available", unavailable)
    completer = AsyncMock(return_value=["id-1"])
    completions.register_completer(
        ["test://items/{item_id}", "test_prompt"], "item_id", completer
    )

    template = {"type": "ref/resource", "uri": "test://items/{item_id}"}
    assert await _complete(template, "item_id", "") == []
    prompt = {"type": "ref/prompt", "name": "test_prompt"}
    assert await _complete(prompt, "item_id", "") == []
    assert availability == [
        ("template", "test://items/{item_id}"),
        ("prompt", "test_prompt"),
    ]
    completer.assert_not_awaited()
    authenticate.assert_not_awaited()
