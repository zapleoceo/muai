"""Подсказка тому, кто вернул сданную работу серверного исполнителя без признака доработки."""
from __future__ import annotations

import logging

from vera_shared.db.engine import get_session
from vera_shared.office.executors.broker_return_kinds import other_agent
from vera_shared.office.executors.broker_returns import pickup_returns

log = logging.getLogger(__name__)

RETURN_HINT = ("Работа уже сдана, серверный исполнитель эту карточку не возьмёт. Нужна доработка: возьми "
               "карточку и верни её с заметкой, которая начинается «Возврат на доработку:», дальше замечания.")


async def return_hint(room: str, task_id: str, agent: str, status: str) -> str | None:
    """Подсказка тому, кто вернул в очередь работу серверного исполнителя без признака доработки."""
    if status != "open" or not other_agent(agent):
        return None
    try:
        async with get_session() as s:
            past = await pickup_returns(s, room, task_id)
    except Exception as exc:  # карточка уже отпущена: сбой подсказки не должен выглядеть отказом
        log.warning("return hint of %s: %s", task_id, type(exc).__name__)
        return None
    return RETURN_HINT if past.by_broker and past.submitted else None
