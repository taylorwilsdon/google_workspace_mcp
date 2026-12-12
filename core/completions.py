"""
Argument completion (MCP ``completion/complete``) for resource templates and prompts.

A server has a single completion handler; services register a completer per
(reference, argument) pair when their module is imported, so only the services
that are loaded answer completions. A completer is an async callable taking the
partial value and the arguments already supplied, returning candidate values.
"""

import logging
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

from fastmcp import Context
from mcp.types import (
    CompletionArgument,
    CompletionContext,
    PromptReference,
    ResourceTemplateReference,
)

from core.server import auth_info_middleware, server
from core.tool_registry import is_component_available
from core.toolset_header_middleware import requested_tools

logger = logging.getLogger(__name__)

# Completions are typed-ahead hints: keep each one to a single small API page.
MAX_COMPLETION_VALUES = 20

Completer = Callable[..., Awaitable[List[str]]]

_completers: Dict[Tuple[str, str], Completer] = {}


def register_completer(refs: Iterable[str], argument: str, completer: Completer):
    """Answer completions of ``argument`` for each prompt name or URI template in ``refs``."""
    if not _completers:
        server.add_completion_handler(complete_argument)
    for ref in refs:
        _completers[(ref, argument)] = completer


async def complete_argument(
    ref: PromptReference | ResourceTemplateReference,
    argument: CompletionArgument,
    context: Optional[CompletionContext],
) -> Optional[List[str]]:
    """Route a completion request to the completer registered for it."""
    if isinstance(ref, ResourceTemplateReference):
        kind, key = "template", ref.uri
    else:
        kind, key = "prompt", ref.name
    completer = _completers.get((key, argument.name))
    # A filtered-out template or prompt (or its backing tool, including by the
    # request's X-MCP-Tools / X-MCP-Toolsets headers) gets no hints either.
    if completer is None or not is_component_available(
        server, kind, key, requested_tools()
    ):
        return None
    arguments: Dict[str, Any] = dict((context.arguments or {}) if context else {})
    async with Context(fastmcp=server) as ctx:
        try:
            await auth_info_middleware.authenticate(ctx)
            values = await completer(value=argument.value, arguments=arguments)
        except Exception as exc:
            # A hint that cannot be computed is an empty hint, not a protocol error.
            logger.info("Completion of %s.%s unavailable: %s", key, argument.name, exc)
            return None
    # require_google_service returns a message string, not values, when the
    # account has not granted the scope.
    if not isinstance(values, list):
        logger.info("Completion of %s.%s unavailable: %s", key, argument.name, values)
        return None
    return values[:MAX_COMPLETION_VALUES]
