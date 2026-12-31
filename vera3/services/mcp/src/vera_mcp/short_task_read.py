"""Короткий набор Офиса: чтение карточек. Список строками, полный текст только в task_get."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared.room.task_card import read_card

from vera_mcp.auth import client_of
from vera_mcp.room_common import Ident, Instance
from vera_mcp.room_redact import events_view, questions_view, task_view
from vera_mcp.room_task_tools import room_task_inventory, room_tasks
from vera_mcp.short_access import short_tool
from vera_mcp.short_tools import ROOM, own_cards, session_of
from vera_mcp.short_views import card_line, filled, short_question


async def task_get(
    task_id: Ident, ctx: Context, instance: Instance = None,
    events: Annotated[int, Field(ge=0, le=100)] = 5,
) -> dict[str, Any]:
    """Карточка целиком: ТЗ (brief, если шаг уже другой), текст, шаги (steps), комментарии владельца (comments), вопросы с ответами и последние записи журнала. events задаёт, сколько записей показать."""
    found = await read_card(room=ROOM, task_id=task_id, events=events)
    card = filled({**task_view(found["task"]),
                   "attention": (found["task"].get("attention") or {}).get("label")})
    return {"ok": True, "task": card, **filled({
        "questions": [short_question(question) for question in questions_view(found["questions"])],
        "events": [filled({"at": event["at"], "kind": event["kind"], "by": event["session"] or event["agent"],
                           "text": event["text"]}) for event in events_view(found["events"])]})}


async def task_list(
    ctx: Context, instance: Instance = None,
    queue: Literal["open", "unclaimed", "mine", "all"] = "open",
    status: Literal["open", "in_progress", "blocked", "done", "cancelled"] | None = None,
    limit: Annotated[int, Field(ge=1, le=200)] = 30,
    cursor: Annotated[str | None, Field(max_length=1024)] = None,
) -> dict[str, Any]:
    """Карточки по строке: id | название | статус | держатель | следующий шаг, у карточки с шагами в конце «шаги сделано/всего». queue: open незавершённые, unclaimed свободные, mine свои, all весь реестр постранично по cursor."""
    page: dict[str, Any] = {}
    if queue == "mine":
        principal = client_of(ctx)
        cards = await own_cards(principal, instance or "", await session_of(principal, instance))
    elif queue == "all":
        page = await room_task_inventory(limit=limit, cursor=cursor)
        cards = page["tasks"]
    else:
        # С нужным status завершённые карточки тоже видны, поэтому очередь их не отсекает.
        cards = (await room_tasks(status=status, limit=limit,
                                  queue=None if status and queue == "open" else queue))["tasks"]
    lines = [card_line(card) for card in cards if status in (None, card["status"])]
    return {"ok": True, "tasks": lines[:limit],
            **filled({"cursor": page.get("next_cursor"), "restart": page.get("inconsistent") or None})}


READ_TASK_TOOLS = tuple(short_tool(tool) for tool in (task_get, task_list))
