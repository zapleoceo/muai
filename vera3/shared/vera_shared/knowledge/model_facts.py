"""Факты из длинных и денежных событий через модель. Вызов идёт только в свою очередь Брокера.

Запасного маршрута нет: нет очереди — строка ждёт. Факт принимается, только если модель привела дословную
цитату из события и числа факта есть в ней; явно заявленные планы — утверждения о намерении,
а не о будущем результате. Выводы и незнакомые атрибуты отбрасываются.
"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.extraction import (
    MAX_VALUE,
    EventContext,
    Question,
    body_of,
    kept_out,
    make_fact,
    numbered,
    numbers,
)
from vera_shared.knowledge.facts import FACT_KINDS, Fact, NotAFact
from vera_shared.knowledge.queue import Mutation
from vera_shared.llm.client import chat_async
from vera_shared.llm.prompt_json import unfenced
from vera_shared.llm.queue_route import KNOWLEDGE_FACTS_QUEUE
from vera_shared.llm.templates_core import TEMPLATES
from vera_shared.redact_cut import mask_then_cut
from vera_shared.text_chunks import llm_excerpt

AGENT = "knowledge-facts"
ATTRIBUTES = ("решение", "договорённость", "сумма", "срок", "статус", "показатель",
              "план", "предпочтение", "контакт", "место")
MAX_FACTS = 12
Ask = Callable[[str, int, str], Awaitable[str]]

_FIELDS: dict[str, Any] = {
    "kind": {"type": "string", "enum": sorted(FACT_KINDS)},
    "attribute": {"type": "string", "enum": list(ATTRIBUTES)},
    "value": {"type": "string"}, "unit": {"type": ["string", "null"]}, "quote": {"type": "string"}}
_SCHEMA = {"type": "json_schema", "json_schema": {"name": "knowledge_facts", "strict": True, "schema": {
    "type": "object", "required": ["facts"], "additionalProperties": False, "properties": {"facts": {
        "type": "array", "maxItems": MAX_FACTS, "items": {
            "type": "object", "required": list(_FIELDS), "additionalProperties": False, "properties": _FIELDS}}}}}}


class BadAnswer(ValueError):
    """Ответ модели не разобрать."""


async def ask_broker(prompt: str, event_id: int, key: str) -> str:
    """`key` — строка очереди и номер попытки: незаконченное задание вернётся, а не оплатится второй раз."""
    answer, _ = await chat_async(
        [{"role": "system", "content": TEMPLATES[AGENT]}, {"role": "user", "content": prompt}],
        agent=AGENT, queue=KNOWLEDGE_FACTS_QUEUE, require_queue=True, response_format=_SCHEMA, max_tokens=1800, temperature=0,
        workflow="knowledge_facts", event_id=event_id, idempotency_key=f"knowledge-facts:{key}")
    return answer


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold()


def _items(answer: str) -> list[Any]:
    try:
        items = json.loads(unfenced(answer))["facts"]
    except (ValueError, KeyError, TypeError) as error:
        raise BadAnswer("no facts list") from error
    if not isinstance(items, list):
        raise BadAnswer("facts is not a list")
    return items[:MAX_FACTS]


def parse_facts(answer: str, view: EventView, context: EventContext, mutation: Mutation) -> list[Fact]:
    source, taken, facts = _plain(body_of(view)), set[str](), []
    for item in _items(answer):
        if not isinstance(item, dict):
            continue
        value, quote = str(item.get("value") or "").strip(), _plain(str(item.get("quote") or ""))
        attribute, unit = item.get("attribute"), str(item.get("unit") or "").strip()[:40] or None
        if (not value or not quote or quote not in source or attribute not in ATTRIBUTES
                or not numbers(value) <= numbers(quote)):
            continue
        try:
            fact = make_fact(str(item.get("kind")), attribute, value[:MAX_VALUE], view, context, mutation, unit)
        except NotAFact:
            continue
        facts.append(replace(fact, attribute=numbered(fact.attribute, taken)))
    return facts


async def model_facts(view: EventView, context: EventContext, mutation: Mutation, key: str, ask: Ask,
                      question: Question | None = None) -> list[Fact]:
    """`question` — на что отвечает событие: закрытое личным или кодом закрывает и ответ."""
    if context.topic is None or kept_out(view, context, question):
        return []
    answer = await ask(mask_then_cut(body_of(view), llm_excerpt), view.row_id, key)
    asked = question.ref if question else None
    return [replace(fact, question=asked) for fact in parse_facts(answer, view, context, mutation)]
