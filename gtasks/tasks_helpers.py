"""
Google Tasks Helper Functions

Shared logic for Google Tasks resources and argument completions.
"""

import asyncio
from typing import List


async def complete_task_list_ids(service, value: str, limit: int) -> List[str]:
    """IDs of the user's task lists whose ID or title contains ``value``."""
    response = await asyncio.to_thread(
        service.tasklists().list(maxResults=100, fields="items(id,title)").execute
    )
    needle = value.lower()
    ids = [
        item["id"]
        for item in response.get("items", [])
        if needle in f"{item['id']} {item.get('title', '')}".lower()
    ]
    return ids[:limit]
