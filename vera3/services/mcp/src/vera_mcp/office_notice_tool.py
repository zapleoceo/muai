"""Coordinator-only release of a verified ordinary closure to the configured owner."""
from typing import Literal

from mcp.server.mcpserver import Context
from vera_shared.room.office_notice import manage_notice
from vera_shared.room.office_room_permit import private_permit_cutover

from vera_mcp.auth import client_of


async def room_closure_notice(
    task_id: str, event_id: int, ctx: Context, action: Literal["status", "allow", "hold"] = "status",
    result: str = "", check: str = "", start: str = "невідомо", spent: str = "невідомо",
) -> dict:
    """Dot only. Allow one new confirmed closure after verifying evidence, no prior delivery
    and a non-quiet window. Provide a Ukrainian result and how to check it. Never replay unknown."""
    if action == "allow" and private_permit_cutover() is not None:
        raise ValueError("use the active private closure permit command")
    return await manage_notice(agent=client_of(ctx), task_id=task_id, event_id=event_id,
                               action=action, result=result, check=check, start=start, spent=spent)
