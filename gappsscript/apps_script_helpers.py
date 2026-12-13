"""
Google Apps Script Helper Functions

Shared utilities for Google Apps Script tool responses.
"""

from typing import Any, Dict


def format_script_error(error: Dict[str, Any]) -> str:
    """Format a scripts.run error with each ExecutionError message and stack trace."""
    lines = [error.get("message") or "Unknown error"]
    for detail in error.get("details") or []:
        message, error_type = detail.get("errorMessage"), detail.get("errorType")
        if message:
            lines.append(f"{error_type}: {message}" if error_type else message)
        for frame in detail.get("scriptStackTraceElements") or []:
            function = frame.get("function", "unknown")
            lines.append(f"  at {function} (line {frame.get('lineNumber', '?')})")
    return "\n".join(lines)
