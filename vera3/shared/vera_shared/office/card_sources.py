"""Which cards carry an incoming message. Nothing here proves whose message it is, so every one counts as unproven."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task

INCOMING = "vera-inbox-"


async def unproven_message(db: AsyncSession, room: str, task_id: str) -> bool:
    """The card was created from a message, or the server or an executor tied one to it.

    A checked CI failure adds only facts of the GitHub API, and the owner's own request from Studio has no
    message behind it. Neither closes a card."""
    if task_id.startswith(INCOMING):
        return True
    task = await db.get(Task, (room, task_id))
    if task and any(isinstance(ref, dict) and ref.get("kind") in ("event", "voice_event") for ref in task.refs or ()):
        return True
    brief = await db.get(Item, ("office_pm", task_id))
    if brief and any(str(ref).isdecimal() for ref in brief.body.get("sources") or ()):
        return True
    for kind, ref, receipt in await db.execute(
            select(Inbox.source_kind, Inbox.source_ref, Inbox.kv_receipt).where(Inbox.task_id == task_id)):
        if not (receipt or {}).get("ci_key") if kind == "event" else not ref.startswith("studio-"):
            return True
    return bool(await db.scalar(select(Message.id).where(
        Message.room == room, Message.task_id == task_id, Message.from_agent == "office_dashboard",
        Message.message_id.startswith("inbox-fact-")).limit(1)))