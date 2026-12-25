"""Разбор фактов: взять строки очереди, получить факты, записать. По умолчанию выключен (`KNOWLEDGE_FACTS`).

Транзакции, порядок мутаций и доступ ведёт `processing`; между чтением события и записью фактов
`finish_item` заново сверяет ревизию, поэтому медленный ответ модели устаревший факт не запишет.
"""
from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.extraction import EventContext, rule_facts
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
from vera_shared.llm.client import LLMCallFailed, LLMCoolingDown, LLMJobPending
from vera_shared.llm.queue_route import KNOWLEDGE_FACTS_QUEUE, queue_usable

log = logging.getLogger(__name__)

#: Ответы модели ждут по очереди: столько успевает закончиться до `processing.STUCK_AFTER`.
MODEL_BATCH = 3
PENDING_RETRY = timedelta(minutes=5)
NO_MODEL_RETRY = timedelta(hours=1)

_CONTEXT = """
SELECT e.id, e.project, (SELECT CASE WHEN min(a.entity_id) = max(a.entity_id) THEN min(a.entity_id) END
    FROM event_entities a WHERE a.event_id = e.id AND a.role = 'author' AND a.scope_ok) AS author
FROM events e WHERE e.id = ANY(CAST(:ids AS bigint[]))"""


async def load_contexts(s: AsyncSession, row_ids: Iterable[int]) -> dict[int, EventContext]:
    rows = await s.execute(text(_CONTEXT), {"ids": list(row_ids)})
    return {row[0]: EventContext(row[1], row[2]) for row in rows}


async def _read(item: Claimed) -> tuple[EventView, EventContext] | None:
    """None — события в той же ревизии уже нет или его источник закрыт."""
    if item.row_id is None:
        return None
    async with get_session() as s:
        views = await load_views(s, [item.row_id], (await load_accounts(s)).is_open)
        contexts = await load_contexts(s, [item.row_id])
    view = next((v for v in views if isinstance(v, EventView) and v.ref == item.mutation.ref), None)
    return (view, contexts.get(item.row_id, EventContext())) if view else None


async def _process(item: Claimed, ask: Ask | None) -> str:
    if item.mutation.change is Change.RETRACTED:
        return "retracted" if await finish_item(item) else "outdated"
    found = await _read(item)
    if found is None:
        await postpone_item(item, "revision_changed", CHANGED_RETRY)
        return "changed"
    facts = (await model_facts(*found, item.mutation, f"{item.key}:{item.attempts}", ask) if ask
             else rule_facts(*found, item.mutation))
    if not await finish_item(item, facts):
        return "outdated"
    return "facts" if facts else "empty"


async def _attempt(item: Claimed, ask: Ask | None) -> str:
    """Отказ Брокера до ответа попытку не тратит, а сбой или непонятный ответ — тратит."""
    try:
        return await _process(item, ask)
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
        done[await _attempt(item, None)] += 1
    if mode is FactsMode.MODEL and queue_usable(KNOWLEDGE_FACTS_QUEUE):
        for item in await claim_items(MODEL_BATCH, scope=ClaimScope(since, needs_model=True)):
            done[await _attempt(item, ask)] += 1
    return done
