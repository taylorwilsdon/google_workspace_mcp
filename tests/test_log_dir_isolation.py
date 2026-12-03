"""Test runs never append to a running server's log file."""

import logging
import os

import main  # noqa: F401


def test_server_debug_log_stays_out_of_the_default_log_dir():
    default_dir = os.path.join(os.path.expanduser("~"), ".google_workspace_mcp")
    file_logs = [
        h.baseFilename
        for h in logging.getLogger().handlers
        if isinstance(h, logging.FileHandler)
    ]
    assert not [f for f in file_logs if f.startswith(default_dir)], file_logs
