"""
Google Tasks MCP resources and argument completions.

None of these are tools, so they add nothing to the tool list. Reads go
through the tool they are backed by, so output and errors match the tool.
"""

import logging
from typing import Any, Dict, List, Optional

from auth.service_decorator import require_google_service
from core.completions import MAX_COMPLETION_VALUES, register_completer
from core.server import server
from core.tool_registry import backed_by_tool
from gtasks.tasks_helpers import complete_task_list_ids
from gtasks.tasks_tools import get_task, list_tasks

logger = logging.getLogger(__name__)

TASK_LIST_URI = "gtasks://lists/{task_list_id}/tasks"
TASK_URI = "gtasks://lists/{task_list_id}/tasks/{task_id}"

# Tasks listed by the task list resource; list_tasks pages through up to this many.
TASK_LIST_RESOURCE_MAX_TASKS = 100


@server.resource(
    TASK_LIST_URI,
    name="task_list",
    title="Task List",
    description="Tasks of a Google Tasks list (up to 100), nested under their parents.",
)
@backed_by_tool("list_tasks")
async def task_list_resource(task_list_id: str) -> str:
    return await list_tasks(
        task_list_id=task_list_id, max_results=TASK_LIST_RESOURCE_MAX_TASKS
    )


@server.resource(
    TASK_URI,
    name="task",
    title="Task",
    description="Details of a Google Tasks task: title, notes, status and due date.",
)
@backed_by_tool("get_task")
async def task_resource(task_list_id: str, task_id: str) -> str:
    return await get_task(task_list_id=task_list_id, task_id=task_id)


@require_google_service("tasks", "tasks_read")
async def _complete_task_list_id(
    service,
    value: str,
    arguments: Dict[str, Any],
    user_google_email: Optional[str] = None,
) -> List[str]:
    return await complete_task_list_ids(service, value, MAX_COMPLETION_VALUES)


register_completer([TASK_LIST_URI, TASK_URI], "task_list_id", _complete_task_list_id)
