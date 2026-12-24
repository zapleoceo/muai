"""Единый вход «найди»: простой вопрос — обычный поиск без модели, сложный — ответ модели.

Простой запрос — короткий поиск записи («телефон Анны», «договор аренды виллы»):
brain-search отдаёт ранжированные события в режиме `retrieve_only`, модель не
зовётся. Сложный — вопрос «почему / как / сколько / что решили», сравнение,
итог или длинная формулировка: агентный цикл brain-search сам добирает контекст
инструментами и отвечает. Модели — только очередь памяти, та же, что у `judge`
(`memory.model`). Вызывающий может задать режим явно.
Модели памяти выключены, очереди нет или она не ответила — обычный поиск.
"""
from __future__ import annotations

import re
from typing import Any, Literal

from vera_shared.memory.model import models_ready
from vera_shared.search_client import search_brain

Mode = Literal["auto", "search", "answer"]
MAX_SIMPLE_WORDS = 6
_NEEDS_REASONING = re.compile(
    r"\b(почему|зачем|как|каким образом|сколько|сравни\w*|объясни\w*|расскажи\w*|"
    r"опиши\w*|итог\w*|вывод\w*|резюм\w*|подыто\w*|что решил\w*|что известно|"
    r"чем закончил\w*|что случил\w*|why|how|compare|explain|summar\w*)\b",
    re.IGNORECASE,
)


def needs_model(query: str) -> bool:
    """Нужна ли модели сборка контекста и ответ, или хватит обычного поиска."""
    q = query.strip()
    return len(q.split()) > MAX_SIMPLE_WORDS or bool(_NEEDS_REASONING.search(q))


def resolve_mode(query: str, mode: Mode = "auto") -> Literal["search", "answer"]:
    if not models_ready():
        return "search"
    if mode == "auto":
        return "answer" if needs_model(query) else "search"
    return mode


async def find(base_url: str, secret: str, query: str, limit: int = 10,
               mode: Mode = "auto") -> dict[str, Any]:
    """Ответ brain-search плюс `mode`: какой путь сработал. Ошибки поиска —
    `SearchUnavailable`, как у `search_brain`."""
    chosen = resolve_mode(query, mode)
    answer = chosen == "answer"
    data = await search_brain(base_url, secret, query, limit,
                              use_agent=answer, retrieve_only=not answer,
                              memory_only=answer)
    return {**data, "mode": chosen if data.get("answer") else "search"}
