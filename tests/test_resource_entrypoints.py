"""Resources and prompts follow the service selection of both entrypoints."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_LIST_COMPONENTS = """
import asyncio, json
import dotenv
from fastmcp import Client

dotenv.load_dotenv = lambda *args, **kwargs: False

async def list_components(server):
    async with Client(server) as client:
        templates = await client.list_resource_templates()
        prompts = await client.list_prompts()
    return {
        "templates": sorted(t.uri_template for t in templates),
        "prompts": sorted(p.name for p in prompts),
    }
"""

_MAIN = (
    _LIST_COMPONENTS
    + """
import sys
import main

def fake_run(*args, **kwargs):
    print(json.dumps(asyncio.run(list_components(main.server))))
    raise SystemExit(0)

main.server.run = fake_run
sys.argv = ["main.py", *json.loads(sys.argv[1])]
main.main()
"""
)

_FASTMCP_SERVER = (
    _LIST_COMPONENTS
    + """
import fastmcp_server
print(json.dumps(asyncio.run(list_components(fastmcp_server.server))))
"""
)

_SERVER_ENV_PREFIXES = (
    "WORKSPACE_",
    "GOOGLE_",
    "MCP_",
    "OAUTH",
    "FASTMCP_",
    "TRUST_GATEWAY_",
    "GATEWAY_IDENTITY_",
    "EXTERNAL_OAUTH21_",
    "USER_GOOGLE_EMAIL",
)

GMAIL = ["gmail://messages/{message_id}", "gmail://threads/{thread_id}"]
CALENDAR = ["gcalendar://calendars/{calendar_id}/events/{event_id}"]
DRIVE = ["gdrive://files/{file_id}"]
TASKS = [
    "gtasks://lists/{task_list_id}/tasks",
    "gtasks://lists/{task_list_id}/tasks/{task_id}",
]


def _run(tmp_path: Path, script: str, args: list[str], **env_overrides: str) -> dict:
    # The shared server registers its components at import time, so use a fresh
    # interpreter per configuration.
    inherited = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(_SERVER_ENV_PREFIXES)
    }
    env = {
        **inherited,
        "TRUST_GATEWAY_IDENTITY": "false",
        "GOOGLE_OAUTH_CLIENT_ID": "test-client-id",
        "GOOGLE_OAUTH_CLIENT_SECRET": "test-client-secret",
        "MCP_ENABLE_OAUTH21": "false",
        "WORKSPACE_MCP_STATELESS_MODE": "false",
        "WORKSPACE_MCP_LOG_DIR": str(tmp_path / "logs"),
        "WORKSPACE_MCP_CREDENTIALS_DIR": str(tmp_path / "credentials"),
        **env_overrides,
    }
    result = subprocess.run(
        [sys.executable, "-c", script, json.dumps(args)],
        cwd=os.path.dirname(os.path.dirname(__file__)),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_only_loaded_services_expose_resources_and_prompts(tmp_path: Path) -> None:
    components = _run(tmp_path, _MAIN, ["--tools", "gmail", "calendar", "sheets"])

    assert components == {
        "templates": sorted(CALENDAR + GMAIL),
        "prompts": ["prepare_meeting", "summarize_inbox"],
    }


def test_disabled_backing_tool_hides_its_resource_and_prompt(tmp_path: Path) -> None:
    components = _run(
        tmp_path,
        _MAIN,
        ["--tools", "gmail"],
        WORKSPACE_MCP_DISABLED_TOOLS="search_gmail_messages,get_gmail_thread_content",
    )

    assert components == {"templates": ["gmail://messages/{message_id}"], "prompts": []}


@pytest.mark.parametrize(
    ("script", "args"),
    [
        (
            _MAIN,
            [
                "--tools",
                *"drive docs sheets slides forms gmail calendar tasks contacts".split(),
            ],
        ),
        (_FASTMCP_SERVER, []),
    ],
    ids=["main", "fastmcp_server"],
)
def test_external_oauth21_deployment_registers_everything(
    tmp_path: Path, script: str, args: list[str]
) -> None:
    components = _run(
        tmp_path,
        script,
        args,
        MCP_ENABLE_OAUTH21="true",
        EXTERNAL_OAUTH21_PROVIDER="true",
        WORKSPACE_MCP_DISABLE_LOCAL_FILES="true",
    )

    assert components == {
        "templates": sorted(CALENDAR + DRIVE + GMAIL + TASKS),
        "prompts": ["prepare_meeting", "review_document", "summarize_inbox"],
    }
