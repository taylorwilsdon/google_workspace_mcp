import os
import shutil
import tempfile

import pytest

import auth.google_auth as google_auth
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
