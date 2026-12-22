"""Сверка двух фактов моделью: то же ли это утверждение, только иными словами.

Зовётся из `remember_fact` когда похожая запись есть, но слова
в ней другие. Модели — очередь Брокера `memory_queue()` (цепочка шагов задана в
настройках Брокера, в коде Веры имён моделей нет). Любой сбой — `None`:
вызывающий тогда просто записывает новый факт.
"""
from __future__ import annotations

import json
import logging
import os

from vera_shared.llm.client import LLMCallFailed, chat_async
from vera_shared.llm.templates_search import TEMPLATES

log = logging.getLogger(__name__)

AGENT = "memory-judge"
DEFAULT_QUEUE = "agent.memory"
PROMPT = TEMPLATES[AGENT]


def memory_queue() -> str:
    """Имя очереди Брокера для моделей памяти — из настроек сервиса."""
    return os.environ.get("MEMORY_AGENT_QUEUE", "").strip() or DEFAULT_QUEUE


def _verdict(raw: str) -> bool | None:
    try:
        data = json.loads(raw.strip().removeprefix("```json").removesuffix("```"))
    except ValueError:
        return None
    same = data.get("same") if isinstance(data, dict) else None
    return same if isinstance(same, bool) else None


def allowed_for(scope: str) -> bool:
    """Тексты фактов уходят в модель только для областей из `MEMORY_JUDGE_SCOPES`; пусто — ни для кого."""
    raw = os.environ.get("MEMORY_JUDGE_SCOPES", "")
    return scope in {name.strip() for name in raw.split(",") if name.strip()}


async def same_fact(new_text: str, old_text: str) -> bool | None:
    """True — то же утверждение, False — другое, None — модель не ответила."""
    payload = json.dumps({"old": old_text, "new": new_text}, ensure_ascii=False)
    try:
        raw, _meta = await chat_async(
            messages=[{"role": "user", "content": f"{PROMPT}\n\n{payload}"}],
            capability="chat:smart", response_format={"type": "json_object"},
            temperature=0, workflow="memory", agent=AGENT, queue=memory_queue())
    except LLMCallFailed as e:
        log.warning("memory judge unavailable (%s) — plain write", type(e).__name__)
        return None
    verdict = _verdict(raw)
    if verdict is None:
        log.warning("memory judge returned no verdict — plain write")
    return verdict
