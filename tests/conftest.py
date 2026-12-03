import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import pytest

import auth.google_auth as google_auth
import core.utils
from auth.oauth_config import reload_oauth_config


def pytest_configure(config):
    """Keep test runs out of a running server's log file.

    main.py and fastmcp_server.py turn on file logging when imported,
    appending to ~/.google_workspace_mcp/logs/mcp_server_debug.log, the file a
    running server writes. Test modules import them during collection, before
    any fixture runs, so point the log dir at a throwaway one here.
    """
    config._test_log_dir = tempfile.mkdtemp(prefix="workspace-mcp-test-logs-")
    os.environ["WORKSPACE_MCP_LOG_DIR"] = config._test_log_dir


def pytest_unconfigure(config):
    shutil.rmtree(getattr(config, "_test_log_dir", ""), ignore_errors=True)


@pytest.fixture(autouse=True)
def _reset_oauth_config():
    """Rebuild the OAuth config singleton after each test.

    Tests that set env vars and reload the config would otherwise leave a
    singleton built from their env (stateless mode, transport, OAuth 2.1) for
    every test that follows. As an argument-free autouse fixture this tears
    down after ``monkeypatch`` has restored the env, so the rebuild sees it.
    """
    yield
    reload_oauth_config()


@pytest.fixture(autouse=True)
def _empty_http_pool():
    """Keep connections recycled by one test, often mocks, out of the next."""
    google_auth._idle_http.clear()
    yield
    google_auth._idle_http.clear()


@dataclass
class FileRace:
    """An allowed and an outside directory, with a hook that fires as a path passes validation."""

    allowed: Path
    outside: Path
    monkeypatch: pytest.MonkeyPatch

    def once_validated(self, swap: Callable[[], None]) -> None:
        """Run ``swap`` once, as the first path validation completes."""
        allowed_dirs = core.utils._get_allowed_file_dirs
        pending = [swap]

        def allowed_dirs_then_swap() -> list[Path]:
            dirs = allowed_dirs()
            if pending:
                pending.pop()()
            return dirs

        self.monkeypatch.setattr(
            core.utils, "_get_allowed_file_dirs", allowed_dirs_then_swap
        )

    def link_out(self, name: str) -> Path:
        """Return an allowed file that becomes a link to an outside secret once validated."""
        path = self.allowed / name
        path.write_bytes(b"inside")
        secret = self.outside / name
        secret.write_bytes(b"OUTSIDE-SECRET")

        def swap() -> None:
            path.unlink()
            path.symlink_to(secret)

        self.once_validated(swap)
        return path


@pytest.fixture
def file_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FileRace:
    """Local file access limited to ``allowed``, with a hook to swap paths mid-validation."""
    race = FileRace(tmp_path / "allowed", tmp_path / "outside", monkeypatch)
    race.allowed.mkdir()
    race.outside.mkdir()
    monkeypatch.delenv("WORKSPACE_MCP_DISABLE_LOCAL_FILES", raising=False)
    monkeypatch.setattr(core.utils, "is_stateless_mode", lambda: False)
    monkeypatch.setenv("ALLOWED_FILE_DIRS", str(race.allowed))
    return race
