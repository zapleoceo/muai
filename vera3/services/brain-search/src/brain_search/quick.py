"""Быстрый ответ на короткий справочный голосовой вопрос: один вызов LLM, без поиска.

Поиск по памяти, эмбеддинг и агентный цикл для «17 в квадрате» не нужны и стоят
секунды. Модель обязана отказаться маркером `QUICK_DECLINE`, если для ответа нужны
действия, свежие данные или личная память: тогда бот отдаёт задачу исполнителю.
"""
from __future__ import annotations

import asyncio
import logging
import os

from vera_shared.llm.client import LLMCallFailed, chat_async
from vera_shared.llm.templates_search import TEMPLATES
from vera_shared.redact_view import redact_view
from vera_shared.voice_help.quick_route import QUICK_DECLINE

from brain_search.models import AnswerResponse

log = logging.getLogger(__name__)

QUICK_DEADLINE_S = float(os.environ.get("QUICK_ANSWER_DEADLINE_S", "8"))

def _declined() -> AnswerResponse:
    return AnswerResponse(answer=QUICK_DECLINE, results=[], provider=None, cost_usd=0.0)


def quick_messages(question: str) -> list[dict[str, str]]:
    """Шаблон — системным сообщением, вопрос — отдельным. Найденного нет: поиск не идёт."""
    return [{"role": "system", "content": TEMPLATES["search-quick"]},
            {"role": "user", "content": f"Вопрос: {question}"}]


async def quick_answer(question: str) -> AnswerResponse:
    try:
        text, meta = await asyncio.wait_for(
            chat_async(messages=quick_messages(question),
                       capability="chat:fast", max_tokens=300, temperature=0.2,
                       workflow="search", agent="search-quick", poll_deadline_s=QUICK_DEADLINE_S),
            timeout=QUICK_DEADLINE_S + 2)
    except (TimeoutError, LLMCallFailed) as e:
        log.warning("quick answer failed: %s", type(e).__name__)
        return _declined()
    text = (text or "").strip()
    if not text or QUICK_DECLINE in text:
        return _declined()
    return AnswerResponse(answer=redact_view(text), results=[],
                          provider=meta.get("provider"), cost_usd=meta.get("cost_usd") or 0.0)
