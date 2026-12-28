"""Причина ожидания в ответе Пульта агенту: номер карточки остаётся, только если читателю видна сама карточка."""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.batch_claims import HIDDEN

from dashboard.console.waits import reader_may_name, reads_personal

# Последние три повторяют текст записи журнала вне самого журнала.
_REASONS = frozenset({"attention_reason", "wait_obstacle", "waiting_reason", "wait", "reason", "depends_on",
                      "progress_text", "progress", "note"})
_WORD = re.compile(r"[\w-]+")


def _mapped(value: Any, change: Callable[[str], str], inside: bool = False) -> Any:
    """Тот же ответ, где `change` применена к строкам причин и к любой записи журнала."""
    if isinstance(value, str):
        return change(value) if inside else value
    if isinstance(value, list):
        return [_mapped(one, change, inside) for one in value]
    if isinstance(value, dict):
        event = "kind" in value
        return {key: ({field: _mapped(item, change, inside or field in ("actor", "condition"))
                       for field, item in one.items()} if key == "board_action" and isinstance(one, dict)
                      else _mapped(one, change, inside or key in _REASONS or event and key in ("text", "data")))
                for key, one in value.items()}
    return value


async def hide_numbers(answer: Any) -> Any:
    """Владельцу, Дуэту и DOT ответ отдаётся как есть, без запроса в базу."""
    if reads_personal():
        return answer
    words: set[str] = set()

    def collect(text: str) -> str:
        words.update(_WORD.findall(text))
        return text

    _mapped(answer, collect)
    t = RoomTaskRow
    async with get_session() as s:
        cards = (await s.execute(select(t.task_id, t.project, t.personal))).all()
    met = [card for card in cards if words.issuperset(_WORD.findall(card.task_id))]
    closed = {card.task_id for card in met if not reader_may_name(card)}
    if not closed:
        return answer
    # Более длинный номер с тем же началом совпадает первым и остаётся целым.
    names = {card.task_id for card in met if card.task_id.startswith(tuple(closed))}
    known = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    number = re.compile(rf"(?<![\w-])(?:{known})(?![\w-])")
    return _mapped(answer, lambda text: number.sub(lambda m: HIDDEN if m[0] in closed else m[0], text))
