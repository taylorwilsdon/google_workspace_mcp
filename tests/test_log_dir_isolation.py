"""Test runs never append to a running server's log file."""

import logging
import os

os.environ["WORKSPACE_MCP_STATELESS_MODE"] = "false"

import main  # noqa: E402, F401


def test_server_debug_log_goes_to_the_test_log_dir():
    test_log_dir = os.path.realpath(os.environ["WORKSPACE_MCP_LOG_DIR"])
    server_logs = [
        os.path.realpath(h.baseFilename)
        for h in logging.getLogger().handlers
        if isinstance(h, logging.FileHandler)
        and os.path.basename(h.baseFilename) == "mcp_server_debug.log"
    ]
    assert server_logs, "main did not configure file logging"
    assert all(os.path.dirname(f) == test_log_dir for f in server_logs), server_logs
