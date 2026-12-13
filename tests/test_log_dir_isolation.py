"""Test runs never append to a running server's log file."""

import os
import subprocess
import sys
from pathlib import Path

# main keeps stdout for the MCP protocol and logs to stderr, so the
# child process reports the handler paths through a file.
_CHECK = """
import logging, os, sys
import main
server_logs = [
    os.path.realpath(h.baseFilename)
    for h in logging.getLogger().handlers
    if isinstance(h, logging.FileHandler)
    and os.path.basename(h.baseFilename) == "mcp_server_debug.log"
]
with open(sys.argv[1], "w") as out:
    out.write("\\n".join(server_logs))
"""


def test_server_debug_log_goes_to_the_test_log_dir(tmp_path):
    """main, imported fresh in normal mode, logs only into the test log dir."""
    test_log_dir = os.path.realpath(os.environ["WORKSPACE_MCP_LOG_DIR"])
    report = tmp_path / "server_logs.txt"
    subprocess.run(
        [sys.executable, "-c", _CHECK, str(report)],
        cwd=Path(__file__).resolve().parent.parent,
        env={**os.environ, "WORKSPACE_MCP_STATELESS_MODE": "false"},
        capture_output=True,
        timeout=60,
        check=True,
    )
    server_logs = report.read_text().splitlines()
    assert server_logs, "main did not configure file logging"
    assert all(os.path.dirname(f) == test_log_dir for f in server_logs), server_logs
