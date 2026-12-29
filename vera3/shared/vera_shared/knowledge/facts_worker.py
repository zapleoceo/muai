"""Разбор фактов: взять строки очереди, получить факты, записать. По умолчанию выключен (`KNOWLEDGE_FACTS`).

Транзакции, порядок мутаций и доступ ведёт `processing`; между чтением события и записью фактов
`finish_item` заново сверяет ревизию, поэтому медленный ответ модели устаревший факт не запишет.
"""
from __future__ import annotations

import logging
from collections import Counter
from dataclasses import replace
from datetime import timedelta

from vera_shared.db.engine import get_session
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.answers import load_questions
from vera_shared.knowledge.event_context import load_contexts
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.extraction import UNMARKED_RULE, EventContext, Question, rule_facts
from vera_shared.knowledge.facts import Fact
from vera_shared.knowledge.intake_repo import load_views
from vera_shared.knowledge.mode import FactsMode, facts_mode, facts_since
from vera_shared.knowledge.model_facts import Ask, BadAnswer, ask_broker, model_facts
from vera_shared.knowledge.processing import (
    CHANGED_RETRY,
    Claimed,
    ClaimScope,
    claim_items,
    drop_stale_facts,
    fail_item,
    finish_item,
    postpone_item,
)
from vera_shared.knowledge.queue import Change
from vera_shared.knowledge.work_quotes import quote_facts
from vera_shared.knowledge.work_scope import WORK_MEMORY
from vera_shared.llm.client import LLMCallFailed, LLMCoolingDown, LLMJobPending
from vera_shared.llm.queue_route import KNOWLEDGE_FACTS_QUEUE, queue_usable

log = logging.getLogger(__name__)

#: Ответы модели ждут по очереди: столько успевает закончиться до `processing.STUCK_AFTER`.
MODEL_BATCH = 3
PENDING_RETRY = timedelta(minutes=5)
NO_MODEL_RETRY = timedelta(hours=1)


Read = tuple[EventView, EventContext, dict[int, Question | None]]


async def _read(item: Claimed, unmarked_is_work: bool) -> Read | None:
    """None — события в той же ревизии уже нет или его источник закрыт."""
    if item.row_id is None:
        return None
    async with get_session() as s:
        is_open = (await load_accounts(s)).is_open
        views = await load_views(s, [item.row_id], is_open)
        view = next((v for v in views if isinstance(v, EventView) and v.ref == item.mutation.ref), None)
        if view is None:
            return None
        contexts = await load_contexts(s, [item.row_id], unmarked_is_work=unmarked_is_work)
        return view, contexts.get(item.row_id, EventContext()), await load_questions(s, [view], is_open)


async def _extract(found: Read, item: Claimed, ask: Ask | None) -> list[Fact]:
    """Ответ, у которого не видно исходного сообщения, ничего не утверждает: ни по правилам, ни для модели."""
    view, context, questions = found
    question = questions.get(view.row_id)
    if view.row_id in questions and question is None:
        return []
    if ask:
        return await model_facts(view, context, item.mutation, f"{item.key}:{item.attempts}", ask, question)
    facts = rule_facts(view, context, item.mutation, question)
    return facts + quote_facts(view, context, item.mutation, question)


async def _process(item: Claimed, ask: Ask | None, unmarked_is_work: bool) -> str:
    if item.mutation.change is Change.RETRACTED:
        return "retracted" if await finish_item(item) else "outdated"
    found = await _read(item, unmarked_is_work)
    if found is None:
        await postpone_item(item, "revision_changed", CHANGED_RETRY)
        return "changed"
    work_memory = found[0].triage.get(WORK_MEMORY) is True
    facts = await _extract(found, item, None if work_memory else ask)
    if unmarked_is_work:
        facts = [replace(fact, rule=UNMARKED_RULE) for fact in facts]
    options = {"work_memory": True, "unmarked_is_work": unmarked_is_work} if work_memory else {}
    if not await finish_item(item, facts, **options):
        return "outdated"
    return "facts" if facts else "empty"


async def _attempt(item: Claimed, ask: Ask | None, unmarked_is_work: bool = False) -> str:
    """Отказ Брокера до ответа попытку не тратит, а сбой или непонятный ответ — тратит."""
    try:
        return await _process(item, ask, unmarked_is_work)
    except LLMJobPending:
        await postpone_item(item, "model_pending", PENDING_RETRY)
        return "pending"
    except LLMCallFailed as error:
        if isinstance(error, LLMCoolingDown) or not queue_usable(KNOWLEDGE_FACTS_QUEUE):
            await postpone_item(item, "no_model", NO_MODEL_RETRY)
            return "no_model"
        await fail_item(item, "model_failed")
    except BadAnswer:
        await fail_item(item, "bad_answer")
    except Exception as error:
        # Текст ошибки базы содержит параметры запроса, то есть сами факты.
        log.error("knowledge-facts: строка не разобрана, %s", type(error).__name__)
        await fail_item(item, "error")
    return "failed"


async def run_facts(limit: int, ask: Ask = ask_broker) -> Counter[str]:
    """Один проход. Пустой счётчик — разбирать нечего или разбор выключен."""
    mode, since, done = facts_mode(), facts_since(), Counter[str]()
    if mode is FactsMode.OFF or since is None:
        return done
    if stale := await drop_stale_facts(since, limit):
        done["stale"] = stale
    for item in await claim_items(limit, scope=ClaimScope(since)):
        # Записи без отметки берёт только режим правил: с моделью они по-прежнему закрыты.
        done[await _attempt(item, None, unmarked_is_work=mode is FactsMode.RULES)] += 1
    if mode is FactsMode.MODEL and queue_usable(KNOWLEDGE_FACTS_QUEUE):
        for item in await claim_items(MODEL_BATCH, scope=ClaimScope(since, needs_model=True)):
            done[await _attempt(item, ask)] += 1
    return done
