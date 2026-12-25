"""Сверка двух фактов моделью: то же ли это утверждение, только иными словами.

Зовётся из `remember_fact` когда похожая запись есть, но слова
в ней другие. Модели — только очередь памяти (`memory.model`, цепочка шагов задана в
настройках Брокера, в коде Веры имён моделей нет). Любой сбой — `None`:
вызывающий тогда просто записывает новый факт.
"""
from __future__ import annotations

import json
import logging

from vera_shared.llm.client import LLMCallFailed
from vera_shared.llm.redact_boundary import MaskedText, masked_json
from vera_shared.llm.templates_search import TEMPLATES
from vera_shared.memory.model import memory_chat

log = logging.getLogger(__name__)

AGENT = "memory-judge"
PROMPT = TEMPLATES[AGENT]


def _verdict(raw: str) -> bool | None:
    try:
        data = json.loads(raw.strip().removeprefix("```json").removesuffix("```"))
    except ValueError:
        return None
    same = data.get("same") if isinstance(data, dict) else None
    return same if isinstance(same, bool) else None


async def same_fact(new_text: str, old_text: str) -> bool | None:
    """True — то же утверждение, False — другое, None — модель не ответила."""
    payload = masked_json({"old": old_text, "new": new_text})
    try:
        raw, _meta = await memory_chat(
            messages=[{"role": "user", "content": MaskedText(f"{PROMPT}\n\n{payload}")}],
            response_format={"type": "json_object"}, temperature=0, workflow="memory", agent=AGENT)
    except LLMCallFailed as e:
        log.warning("memory judge unavailable (%s) — plain write", type(e).__name__)
        return None
    verdict = _verdict(raw)
    if verdict is None:
        log.warning("memory judge returned no verdict — plain write")
    return verdict
