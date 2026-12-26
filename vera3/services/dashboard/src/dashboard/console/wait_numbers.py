"""Причина ожидания в ответе Пульта агенту: номер карточки остаётся, только если читателю видна сама карточка."""
from __future__ import annotations

import re
from collections.abc import Callable
from itertools import batched
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import load_only
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.batch_claims import HIDDEN

from dashboard.console.waits import reader_may_name, reads_personal

_REASONS = frozenset({"attention_reason", "wait_obstacle", "waiting_reason", "wait", "reason", "depends_on"})
_EDGES = re.compile(r"[\s,;=()\[\]{}<>«»\"'`]+")
_CHUNK = 5000


def _mapped(value: Any, change: Callable[[str], str], inside: bool = False) -> Any:
    """Тот же ответ, где `change` применена к строкам причин и к тексту записи журнала об ожидании."""
    if isinstance(value, str):
        return change(value) if inside else value
    if isinstance(value, list):
        return [_mapped(one, change, inside) for one in value]
    if isinstance(value, dict):
        event = value.get("kind") == "waiting"
        return {key: _mapped(one, change, inside or key in _REASONS or event and key == "text")
                for key, one in value.items()}
    return value


async def hide_numbers(answer: Any) -> Any:
    """Владельцу, Дуэту и DOT ответ отдаётся как есть, без запроса в базу."""
    if reads_personal():
        return answer
    words: set[str] = set()

    def collect(text: str) -> str:
        words.update(word.strip(".:!?") for word in _EDGES.split(text))
        return text

    _mapped(answer, collect)
    t, closed = RoomTaskRow, set()
    async with get_session() as s:
        for part in batched(sorted(words - {""}), _CHUNK):
            cards = await s.scalars(select(t).options(load_only(t.room, t.task_id, t.project, t.personal))
                                    .where(t.task_id.in_(part)))
            closed.update(card.task_id for card in cards if not reader_may_name(card))
    if not closed:
        return answer
    names = "|".join(re.escape(key) for key in sorted(closed, key=len, reverse=True))
    number = re.compile(rf"(?<![\w-])(?:{names})(?![\w-])")
    return _mapped(answer, lambda text: number.sub(HIDDEN, text))
