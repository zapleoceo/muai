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
from vera_shared.redact_view import redact_view
from vera_shared.voice_help.quick_route import QUICK_DECLINE

from brain_search.models import AnswerResponse

log = logging.getLogger(__name__)

QUICK_DEADLINE_S = float(os.environ.get("QUICK_ANSWER_DEADLINE_S", "8"))

QUICK_PROMPT = (
    "Ты — Вера, помощница Димы. Он задал голосом короткий вопрос. Ответь сразу, "
    "по-русски, одной-двумя фразами, без вступлений.\n"
    "Отвечай сама только на то, что не зависит от времени и личных данных: "
    "арифметика, общеизвестный факт, определение, перевод, справка.\n"
    f"Если для ответа нужно действие во внешнем мире, свежие данные (цены, курсы, "
    f"погода, новости, состояние серверов), текущие дата или время, личная память "
    f"Димы или ты не уверена в ответе — ответь ровно одним словом {QUICK_DECLINE}.\n\n"
    "Вопрос: "
)


def _declined() -> AnswerResponse:
    return AnswerResponse(answer=QUICK_DECLINE, results=[], provider=None, cost_usd=0.0)


async def quick_answer(question: str) -> AnswerResponse:
    try:
        text, meta = await asyncio.wait_for(
            chat_async(messages=[{"role": "user", "content": QUICK_PROMPT + question}],
                       capability="chat:fast", max_tokens=300, temperature=0.2,
                       workflow="search", poll_deadline_s=QUICK_DEADLINE_S),
            timeout=QUICK_DEADLINE_S + 2)
    except (TimeoutError, LLMCallFailed) as e:
        log.warning("quick answer failed: %s", type(e).__name__)
        return _declined()
    text = (text or "").strip()
    if not text or QUICK_DECLINE in text:
        return _declined()
    return AnswerResponse(answer=redact_view(text), results=[],
                          provider=meta.get("provider"), cost_usd=meta.get("cost_usd") or 0.0)
