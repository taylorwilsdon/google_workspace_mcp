"""Tests for --only-tools: an exact tool allowlist that requests only those tools' scopes."""

import json
import os
import subprocess
import sys
from typing import Iterator

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Keep these tests independent of a developer's local .env. Importing main loads
# .env, and OAuth 2.1 mode changes tool schemas at decoration time.
os.environ["MCP_ENABLE_OAUTH21"] = "false"
os.environ["WORKSPACE_MCP_STATELESS_MODE"] = "false"

SELECTION_ENV_VARS = [
    "WORKSPACE_MCP_TOOLS",
    "WORKSPACE_MCP_TOOL_TIER",
    "WORKSPACE_MCP_PERMISSIONS",
    "WORKSPACE_MCP_READ_ONLY",
    "WORKSPACE_MCP_DISABLED_TOOLS",
]
for _var in SELECTION_ENV_VARS:
    os.environ.pop(_var, None)

import main  # noqa: E402
from auth.scopes import (  # noqa: E402
    BASE_SCOPES,
    DRIVE_FILE_SCOPE,
    GMAIL_READONLY_SCOPE,
    GMAIL_SEND_SCOPE,
    get_scopes_for_tools,
    set_explicit_scopes,
)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# main() swallows ordinary exceptions, so the stop hook hard-exits before any
# server binds a port.
_STOP_AT_TRANSPORT = """
import json, os, sys
import main

def _stop(*_a, **_k):
    from auth.scopes import get_scopes_for_tools
    from core.tool_registry import get_tool_components

    sys.stdout.write(json.dumps({
        "scopes": sorted(get_scopes_for_tools()),
        "surface": sorted(get_tool_components(main.server)),
    }) + "\\n")
    sys.stdout.flush()
    os._exit(0)

main.set_transport_mode = _stop
"""


def _run_main(
    argv: list[str], prelude: str = "", **env: str
) -> subprocess.CompletedProcess[str]:
    """Run main() in a subprocess, since --only-tools mutates the global server."""
    code = f"{_STOP_AT_TRANSPORT}{prelude}\nsys.argv = {['main.py', *argv]!r}\nmain.main()\n"
    run_env = {
        **os.environ,
        "MCP_ENABLE_OAUTH21": "false",
        "WORKSPACE_MCP_STATELESS_MODE": "false",
        **dict.fromkeys(SELECTION_ENV_VARS, ""),
        **env,
    }
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=run_env,
        timeout=120,
    )


class TestExplicitScopeOverride:
    def teardown_method(self) -> None:
        set_explicit_scopes(None)

    def test_override_replaces_service_scopes(self) -> None:
        set_explicit_scopes({GMAIL_SEND_SCOPE})
        scopes = get_scopes_for_tools(["drive", "calendar"])
        assert sorted(scopes) == sorted(set(BASE_SCOPES) | {GMAIL_SEND_SCOPE})

    def test_clearing_override_restores_service_scopes(self) -> None:
        set_explicit_scopes({GMAIL_SEND_SCOPE})
        set_explicit_scopes(None)
        assert (
            set(get_scopes_for_tools(["drive"])) - set(BASE_SCOPES) - {GMAIL_SEND_SCOPE}
        )


class TestStartupGuards:
    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        for var in SELECTION_ENV_VARS:
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(main, "configure_safe_logging", lambda: None)
        yield
        main.set_disabled_tools(set())

    def _exit_message(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        *argv: str,
    ) -> str:
        monkeypatch.setattr(sys, "argv", ["main.py", *argv])
        with pytest.raises(SystemExit) as exc:
            main.main()
        assert exc.value.code == 1
        return capsys.readouterr().err

    def test_unknown_tool_name_exits(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        err = self._exit_message(
            monkeypatch, capsys, "--only-tools", "send_gmail_message", "nope"
        )
        assert "unknown tool name(s) for --only-tools: nope" in err

    @pytest.mark.parametrize(
        "flags",
        [
            ["--read-only"],
            ["--tool-tier", "core"],
            ["--tools", "gmail"],
            ["--permissions", "gmail:send"],
            ["--disabled-tools", "send_gmail_message"],
        ],
        ids=lambda flags: flags[0],
    )
    def test_combined_selector_exits(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        flags: list[str],
    ) -> None:
        err = self._exit_message(
            monkeypatch, capsys, "--only-tools", "send_gmail_message", *flags
        )
        assert "--only-tools cannot be combined" in err

    def test_disabled_tools_env_var_exits(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("WORKSPACE_MCP_DISABLED_TOOLS", "manage_drive_access")
        err = self._exit_message(
            monkeypatch, capsys, "--only-tools", "send_gmail_message"
        )
        assert "--only-tools cannot be combined" in err


class TestStartupRun:
    def test_surface_and_grant_are_exactly_the_selected_tools(self) -> None:
        result = _run_main(
            ["--only-tools", "send_gmail_message", "manage_drive_access"]
        )
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout.strip().splitlines()[-1])

        assert payload["surface"] == ["manage_drive_access", "send_gmail_message"]
        assert payload["scopes"] == sorted(
            set(BASE_SCOPES)
            | {GMAIL_SEND_SCOPE, GMAIL_READONLY_SCOPE, DRIVE_FILE_SCOPE}
        )

    def test_unselected_tool_surviving_removal_fails_startup(self) -> None:
        prelude = """
provider = main.server.local_provider
real_remove = provider.remove_tool

def _remove(name, *a, **k):
    if name == "list_gmail_labels":
        raise RuntimeError("simulated removal failure")
    return real_remove(name, *a, **k)

provider.remove_tool = _remove
"""
        result = _run_main(["--only-tools", "send_gmail_message"], prelude)
        assert result.returncode == 1, result.stdout
        assert "left unselected tool(s): list_gmail_labels" in result.stderr

    def test_selected_tool_removed_by_oauth21_fails_startup(self) -> None:
        result = _run_main(
            ["--only-tools", "start_google_auth", "--transport", "streamable-http"],
            MCP_ENABLE_OAUTH21="true",
            GOOGLE_OAUTH_CLIENT_ID="test-client.apps.googleusercontent.com",
            GOOGLE_OAUTH_CLIENT_SECRET="test-secret",
            WORKSPACE_MCP_PORT="8765",
        )
        assert result.returncode == 1, result.stdout
        assert "selected unavailable tool(s): start_google_auth" in result.stderr
