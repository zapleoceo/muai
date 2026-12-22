"""Прежние имена инструментов Офиса и короткие, которые их заменяют."""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

#: Прежние имена работают две недели после выпуска короткого набора. Кто их ещё зовёт,
#: показывает scripts/office_old_tool_names.sql.
NEW_NAMES: dict[str, str] = {
    "room_executor_register": "hello", "room_instance_hello": "hello", "room_rules_ack": "hello",
    "room_inbox": "inbox", "room_inbox_wait": "inbox", "room_ack": "inbox",
    "room_message_get": "inbox",
    "room_post": "post",
    "room_task_open": "task_open",
    "room_task_next": "task_next",
    "room_task_claim": "task_claim",
    "room_task_history": "task_get",
    "room_tasks": "task_list", "room_task_inventory": "task_list",
    "room_task_update": "task_update", "room_task_progress": "task_update",
    "room_task_state": "task_update", "room_task_wait": "task_update",
    "room_task_release": "task_finish", "room_task_cancel": "task_finish",
    "room_task_ask": "ask_owner", "room_task_answer_ack": "ask_owner",
    "room_task_questions": "ask_owner",
    "room_inbox_event": "event_get",
}
_OLD = re.compile(rf"\b(?:{'|'.join(NEW_NAMES)})\b")


def new_names(text: str) -> str:
    """Подсказки общего кода называют прежние инструменты, короткий набор отвечает своими именами."""
    return _OLD.sub(lambda found: NEW_NAMES[found[0]], text)


def described(tool: Callable[..., Any]) -> str | None:
    """Описание прежнего инструмента с указателем на замену. None оставляет его как есть."""
    new = NEW_NAMES.get(tool.__name__)
    return f"{tool.__doc__}\nКороткая замена: {new}." if new else None
