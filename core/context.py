# core/context.py
import contextvars
import logging
from typing import Optional

from fastmcp.server.dependencies import get_context

logger = logging.getLogger(__name__)

# Request-scoped state key holding the last progress value sent for the request.
_PROGRESS_STATE_KEY = "workspace_mcp_last_progress"

# Context variable to hold injected credentials for the life of a single request.
_injected_oauth_credentials = contextvars.ContextVar(
    "injected_oauth_credentials", default=None
)

# Context variable to hold FastMCP session ID for the life of a single request.
_fastmcp_session_id = contextvars.ContextVar("fastmcp_session_id", default=None)


def get_injected_oauth_credentials():
    """
    Retrieve injected OAuth credentials for the current request context.
    This is called by the authentication layer to check for request-scoped credentials.
    """
    return _injected_oauth_credentials.get()


def set_injected_oauth_credentials(credentials: Optional[dict]):
    """
    Set or clear the injected OAuth credentials for the current request context.
    This is called by the service decorator.
    """
    _injected_oauth_credentials.set(credentials)


def get_fastmcp_session_id() -> Optional[str]:
    """
    Retrieve the FastMCP session ID for the current request context.
    This is called by authentication layer to get the current session.
    """
    return _fastmcp_session_id.get()


def set_fastmcp_session_id(session_id: Optional[str]):
    """
    Set or clear the FastMCP session ID for the current request context.
    This is called when a FastMCP request starts.
    """
    _fastmcp_session_id.set(session_id)


async def report_progress(
    progress: float, total: Optional[float] = None, message: Optional[str] = None
) -> None:
    """Send an MCP progress notification for the current request, if any.

    A no-op outside a request or when the client sent no progress token.
    MCP requires progress to increase with each notification, so a value at or
    below the request's last one (a retried or second download restarting at 0)
    is dropped. Progress is advisory: a failure to deliver it never fails the
    operation.
    """
    try:
        ctx = get_context()
        last = await ctx.get_state(_PROGRESS_STATE_KEY)
        if last is not None and progress <= last:
            return
        await ctx.set_state(_PROGRESS_STATE_KEY, progress, serializable=False)
        await ctx.report_progress(progress, total, message)
    except Exception as exc:
        logger.debug("Progress notification not sent: %s", exc)
