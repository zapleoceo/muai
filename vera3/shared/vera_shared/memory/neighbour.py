"""Похожий факт памяти владельца: поиск кандидата и решение «это тот же факт».

Кандидат — снимок строки (текст на момент поиска). Модель думает долго, поэтому
перед обновлением `remember` сверяет снимок со строкой под блокировкой.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import text as sa_text

from vera_shared.db.engine import get_session
from vera_shared.db.vectors import VEC_TYPE, as_pg_vector
from vera_shared.llm.client import LLMCallFailed, embed
from vera_shared.memory import judge
from vera_shared.memory.model import models_ready
from vera_shared.memory.store import OWNER_ACCOUNTS, SKIPPED_STATUSES

log = logging.getLogger(__name__)

AMBIGUOUS_THRESHOLD = 0.80


@dataclass(frozen=True)
class Neighbour:
    event_id: int
    similarity: float
    text: str


async def find_neighbour(
    text: str, sources: Sequence[str],
) -> tuple[list[float] | None, Neighbour | None]:
    """(q_vec, ближайший видимый факт при сходстве ≥ `AMBIGUOUS_THRESHOLD`);
    (None, None) — эмбеддинг недоступен. q_vec отдаём вызывающему: он пишет его
    сразу (иначе «слепое окно» до триажа)."""
    try:
        vectors = await embed(text)
    except LLMCallFailed as e:
        log.warning("semantic dedup skipped — embed failed: %s", e)
        return None, None
    if not vectors:
        return None, None
    q_vec = vectors[0]
    async with get_session() as s:
        # Без срока давности. «+ 0» в сортировке намеренно уводит запрос с общего
        # ANN-индекса: он вернул бы ближайших среди ВСЕХ событий и отфильтровал
        # бы их до пустоты, а фактов памяти мало — точный перебор дешевле.
        row = (await s.execute(sa_text(f"""
            SELECT e.id, 1 - (ee.embedding_vec <=> CAST(:q AS {VEC_TYPE})) AS sim, e.content_text
            FROM events e
            JOIN event_embeddings ee ON ee.event_id = e.id
            WHERE e.source = ANY(:sources) AND COALESCE(e.account, '') = ANY(:accounts)
              AND NOT e.triage_status = ANY(:skipped)
            ORDER BY (ee.embedding_vec <=> CAST(:q AS {VEC_TYPE})) + 0
            LIMIT 1
        """), {"q": as_pg_vector(q_vec), "accounts": list(OWNER_ACCOUNTS), "sources": list(sources),
               "skipped": list(SKIPPED_STATUSES)})).first()
    if row is None or float(row[1]) < AMBIGUOUS_THRESHOLD:
        return q_vec, None
    return q_vec, Neighbour(row[0], float(row[1]), row[2])


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


async def is_same(text: str, neighbour: Neighbour) -> bool:
    # Близкий вектор не доказывает тождество: «телефон Анны» и «телефон Ольги» почти совпадают.
    if _words(neighbour.text) == _words(text):
        return True
    return models_ready() and await judge.same_fact(text, neighbour.text) is True
