"""Tests for the Google Tasks resources and task list completion."""

from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp import Client

import gtasks.tasks_resources as tasks_resources
from core.server import server
from gtasks.tasks_helpers import complete_task_list_ids


@pytest.mark.asyncio
async def test_task_resources_read_through_their_tools(monkeypatch):
    list_tasks = AsyncMock(return_value="Tasks in list L1")
    get_task = AsyncMock(return_value="Task Details")
    monkeypatch.setattr(tasks_resources, "list_tasks", list_tasks)
    monkeypatch.setattr(tasks_resources, "get_task", get_task)

    async with Client(server) as client:
        (task_list,) = await client.read_resource("gtasks://lists/L1/tasks")
        (task,) = await client.read_resource("gtasks://lists/L1/tasks/T1")

    list_tasks.assert_awaited_once_with(task_list_id="L1", max_results=100)
    get_task.assert_awaited_once_with(task_list_id="L1", task_id="T1")
    assert (task_list.text, task.text) == ("Tasks in list L1", "Task Details")


@pytest.mark.asyncio
async def test_task_list_completion_matches_id_or_title():
    service = Mock()
    service.tasklists.return_value.list.return_value.execute.return_value = {
        "items": [{"id": "L1", "title": "Groceries"}, {"id": "L2", "title": "Work"}]
    }

    assert await complete_task_list_ids(service, "groc", 20) == ["L1"]
    assert await complete_task_list_ids(service, "", 20) == ["L1", "L2"]
