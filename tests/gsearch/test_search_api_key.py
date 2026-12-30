"""The operator's Custom Search API key must never reach the caller."""

import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from googleapiclient.discovery import build
from googleapiclient.http import HttpMockSequence

from core.utils import handle_http_errors
from gsearch import search_tools

API_KEY = "operator-secret-key"


def _undecorated(tool: Any) -> Callable[..., Awaitable[str]]:
    fn = getattr(tool, "fn", tool)
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


@pytest.fixture(autouse=True)
def _search_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_PSE_API_KEY", API_KEY)
    monkeypatch.setenv("GOOGLE_PSE_ENGINE_ID", "engine")


@pytest.mark.asyncio
async def test_line_breaks_are_removed_from_the_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_PSE_API_KEY", "operator-\nsecret-key\r\n")
    http = HttpMockSequence([({"status": "200"}, "{}")])
    service = build("customsearch", "v1", http=http, static_discovery=True)

    await _undecorated(search_tools.search_custom)(
        service, user_google_email="user@example.com", q="cats"
    )

    assert http.request_sequence[0][3]["x-goog-api-key"] == API_KEY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (search_tools.search_custom, {"q": "cats", "num": 100}),
        (search_tools.get_search_engine_info, {}),
    ],
)
@pytest.mark.parametrize("status", ["400", "403", "429"])
async def test_api_key_is_sent_but_never_returned_in_errors(
    tool: Any, arguments: dict[str, Any], status: str
) -> None:
    body = json.dumps({"error": {"code": int(status), "message": "Refused."}})
    http = HttpMockSequence([({"status": status}, body)])
    service = build("customsearch", "v1", http=http, static_discovery=True)
    search = handle_http_errors("search", service_type="customsearch")(
        _undecorated(tool)
    )

    with pytest.raises(ToolError, match="Refused") as error:
        await search(service, user_google_email="user@example.com", **arguments)

    assert API_KEY not in str(error.value)
    uri, _method, _body, headers = http.request_sequence[0]
    assert API_KEY not in uri
    assert headers["x-goog-api-key"] == API_KEY
