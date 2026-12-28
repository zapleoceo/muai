"""Обработка очереди знаний: взять строку, записать факты, снять отозванное, повторить после сбоя.

Зовёт её разбор фактов (`facts_worker`), по умолчанию выключенный. Правила очереди живут здесь:
обработанный `seq` (он же след отзыва) меняется в одной транзакции с фактами.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.knowledge.accounts import SourceAccounts, load_accounts
from vera_shared.knowledge.entity_keys import project_topic
from vera_shared.knowledge.event_context import load_contexts, same_author
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.facts import LIVE, Fact
from vera_shared.knowledge.facts_lock import lock_fact_writes
from vera_shared.knowledge.facts_repo import (
    retract_facts,
    store_facts,
    supersede_before,
)
from vera_shared.knowledge.intake_repo import load_views
from vera_shared.knowledge.origins import readable_rows
from vera_shared.knowledge.queue import (
    Change,
    Mutation,
    QueueStatus,
    SourceRef,
    after_failure,
    applies,
    queue_key,
)
from vera_shared.knowledge.scope import Reader
from vera_shared.knowledge.work_scope import WORK_MEMORY, known_work_rows
from vera_shared.timeutil import utc_naive_now

STUCK_AFTER = timedelta(minutes=15)
CLOSED_RETRY = timedelta(hours=1)
CHANGED_RETRY = timedelta(minutes=1)

_CLAIM = """
SELECT e.source, e.account, e.event_id, q.revision, q.change, q.seq, q.attempts, e.event_row_id, q.queue_key,
       q.change <> 'retracted' AND (e.retracted OR q.seq < e.seq OR q.seq <= e.processed_seq) AS outdated
FROM knowledge_queue q JOIN knowledge_events e ON e.event_key = q.event_key{join}
WHERE q.status = 'pending' AND (q.retry_at IS NULL OR q.retry_at <= :now){scope}
ORDER BY q.priority, q.created_at LIMIT :n FOR UPDATE OF q SKIP LOCKED"""


# Отзыв снимает факты, поэтому ждёт только даты своей записи: строки события у него может уже не быть.
# Устаревшая строка берётся, чтобы её закрыть. Автора события пишет `links_loop`: до его прохода разбирать рано.
# Ответы берёт проход по истории (`facts_pass`): модель вопроса не видит, а без него «да» — не факт.
_IN_SCOPE = """
  AND q.created_at >= :since AND (q.change = 'retracted' OR e.retracted OR q.seq < e.seq OR q.seq <= e.processed_seq
      OR (ev.received_at >= :since AND ev.id <= (SELECT l.event_id FROM link_cursor l WHERE l.name = 'forward')
      AND q.route <> 'review' AND q.reason <> 'answer' AND (q.route = 'model' OR q.reason = 'money') = :model))"""


# Правка могла уйти на проверку или ждать модель, но прежний текст события уже не действует.
_STALE = """
SELECT DISTINCT q.event_key FROM knowledge_queue q JOIN knowledge_events e ON e.event_key = q.event_key
JOIN knowledge_facts f ON f.event_key = q.event_key AND f.current AND f.seq < q.seq
    AND f.status = ANY(CAST(:live AS varchar[]))
WHERE q.status = 'pending' AND q.change <> 'retracted' AND q.created_at >= :since AND NOT e.retracted LIMIT :n"""


@dataclass(frozen=True)
class ClaimScope:
    """Что брать в разбор: принятое не раньше `since`; `needs_model` — строки, которые правилам не по силам."""
    since: datetime
    needs_model: bool = False


@dataclass(frozen=True)
class Claimed:
    """Строка, выданная обработчику. `lease` новый при каждой выдаче: со старым её уже не закрыть."""
    mutation: Mutation
    attempts: int
    row_id: int | None
    lease: str

    @property
    def key(self) -> str:
        return queue_key(self.mutation)


async def _release_stuck(s: AsyncSession, now: datetime) -> None:
    await s.execute(text(
        "UPDATE knowledge_queue SET status = 'pending', started_at = NULL, lease = NULL, outcome = 'worker_lost',"
        " updated_at = :now WHERE status = 'processing' AND started_at < :edge"),
        {"now": now, "edge": now - STUCK_AFTER})


async def _postpone(s: AsyncSession, keys: list[str], outcome: str, now: datetime, delay: timedelta) -> None:
    """Строка ждёт, попытка не тратится, очередь за ней не стоит."""
    if keys:
        await s.execute(text(
            "UPDATE knowledge_queue SET status = 'pending', started_at = NULL, lease = NULL, outcome = :outcome,"
            " retry_at = :at, updated_at = :now WHERE queue_key = ANY(CAST(:keys AS varchar[]))"),
            {"at": now + delay, "now": now, "keys": keys, "outcome": outcome})


async def _close(s: AsyncSession, key: str, status: QueueStatus, outcome: str, now: datetime) -> None:
    await s.execute(text(
        "UPDATE knowledge_queue SET status = :status, outcome = :outcome, started_at = NULL, lease = NULL,"
        " retry_at = NULL, updated_at = :now WHERE queue_key = :key"),
        {"status": status, "outcome": outcome, "now": now, "key": key})


async def claim_items(limit: int, reader: Reader = Reader.OWNER, scope: ClaimScope | None = None) -> list[Claimed]:
    """Доступ проверяется до выдачи строки. Отзыв проходит без проверки: он ничего не раскрывает, а снимает."""
    now, lease = utc_naive_now(), uuid4().hex
    query = _CLAIM.format(join=" LEFT JOIN events ev ON ev.id = e.event_row_id" if scope else "",
                          scope=_IN_SCOPE if scope else "")
    limits = {"since": scope.since, "model": scope.needs_model} if scope else {}
    async with get_session() as s:
        accounts = await load_accounts(s)
        await _release_stuck(s, now)
        rows = (await s.execute(text(query), {"now": now, "n": limit, **limits})).all()
        for row in rows:
            if row[9]:
                await _close(s, row[8], QueueStatus.SKIPPED, "outdated", now)
        found = {r[8]: Claimed(Mutation(SourceRef(r[0], r[1], r[2], r[3]), Change(r[4]), r[5]), r[6], r[7], lease)
                 for r in rows if not r[9]}
        visible = await readable_rows(
            s, [c.row_id for c in found.values() if c.row_id is not None], reader, accounts)
        ready = {key: c for key, c in found.items()
                 if c.mutation.change is Change.RETRACTED or c.row_id in visible}
        await _postpone(s, [key for key in found if key not in ready], "source_closed", now, CLOSED_RETRY)
        if ready:
            await s.execute(text(
                "UPDATE knowledge_queue SET status = 'processing', started_at = :now, lease = :lease,"
                " updated_at = :now WHERE queue_key = ANY(CAST(:keys AS varchar[]))"),
                {"now": now, "lease": lease, "keys": list(ready)})
    return list(ready.values())


async def drop_stale_facts(since: datetime, limit: int) -> int:
    """Снимает факты прежней ревизии, не дожидаясь разбора новой: сама строка остаётся ждать. → сколько снято."""
    async with get_session() as s:
        keys = (await s.scalars(text(_STALE), {"live": sorted(map(str, LIVE)), "since": since, "n": limit})).all()
    dropped = 0
    for key in keys:
        async with get_session() as s:
            await lock_fact_writes(s)
            row = (await s.execute(text("SELECT seq, retracted FROM knowledge_events WHERE event_key = :key FOR UPDATE"),
                                   {"key": key})).first()
            # Отозванное снимает сам отзыв: вместе с фактами он снимает и всё выведенное из них.
            if row is not None and not row[1]:
                dropped += await supersede_before(s, key, row[0])
    return dropped


async def _same_revision(s: AsyncSession, row_id: int, mutation: Mutation, accounts: SourceAccounts) -> bool:
    """Событие могли изменить, а очередь об этом ещё не знает. Закрыть строку нельзя: правку могут и вернуть."""
    views = await load_views(s, [row_id], accounts.is_open)
    return any(isinstance(view, EventView) and view.ref == mutation.ref for view in views)


async def _work_scope_current(s: AsyncSession, row_id: int, accounts: SourceAccounts,
                              facts: list[Fact], unmarked_is_work: bool) -> bool:
    event = await s.get(EventRow, row_id, with_for_update=True, options=(
        load_only(EventRow.source, EventRow.account, EventRow.metadata_, EventRow.triage_metadata),))
    if (event is None or (event.triage_metadata or {}).get(WORK_MEMORY) is not True
            or row_id not in await known_work_rows(s, [event], accounts)):
        return False
    context = (await load_contexts(s, [row_id], unmarked_is_work=unmarked_is_work)).get(row_id)
    topic = project_topic("itstep")
    return bool(context and context.topic == topic and all(fact.entity_id == topic for fact in facts))


async def _processed(s: AsyncSession, key: str, seq: int, now: datetime) -> None:
    await s.execute(text(
        "UPDATE knowledge_events SET processed_seq = :seq, updated_at = :now WHERE event_key = :key"),
        {"seq": seq, "now": now, "key": key})


async def finish_item(item: Claimed, facts: Iterable[Fact] = (), reader: Reader = Reader.OWNER, *,
                      work_memory: bool = False, unmarked_is_work: bool = False) -> bool:
    """Факты, обработанный seq и статус строки — одна транзакция. False — ничего не записано.

    Порядок обработки не равен порядку мутаций: есть мутация старше или событие отозвано — строка
    закрывается без фактов. Строку, которую уже выдали другому, не трогает."""
    now, mutation, facts = utc_naive_now(), item.mutation, list(facts)
    async with get_session() as s:
        await lock_fact_writes(s)
        row = (await s.execute(text(
            "SELECT e.event_key, e.processed_seq, e.retracted, e.event_row_id, e.seq FROM knowledge_events e"
            " JOIN knowledge_queue q ON q.event_key = e.event_key WHERE q.queue_key = :key"
            " AND q.status = 'processing' AND q.lease = :lease FOR UPDATE"),
            {"key": item.key, "lease": item.lease})).first()
        if row is None:
            return False
        accounts = await load_accounts(s)
        retraction = mutation.change is Change.RETRACTED
        if not applies(row[1], mutation) or (not retraction and (row[2] or row[4] > mutation.seq)):
            await _close(s, item.key, QueueStatus.SKIPPED, "outdated", now)
            return False
        if retraction:
            await retract_facts(s, mutation)
        elif row[3] is None or row[3] not in await readable_rows(s, [row[3]], reader, accounts):
            await _postpone(s, [item.key], "source_closed", now, CLOSED_RETRY)
            return False
        elif not await _same_revision(s, row[3], mutation, accounts):
            await _postpone(s, [item.key], "revision_changed", now, CHANGED_RETRY)
            return False
        elif work_memory and not await _work_scope_current(s, row[3], accounts, facts, unmarked_is_work):
            await _processed(s, row[0], mutation.seq, now)
            await _close(s, item.key, QueueStatus.SKIPPED, "work_scope_changed", now)
            return False
        elif not await same_author(s, row[3], facts):
            await _postpone(s, [item.key], "author_changed", now, CHANGED_RETRY)
            return False
        else:
            await store_facts(s, mutation, facts)
        await _processed(s, row[0], mutation.seq, now)
        await _close(s, item.key, QueueStatus.DONE, "applied", now)
    return True


async def postpone_item(item: Claimed, outcome: str, delay: timedelta) -> bool:
    """Строка вернётся через `delay`, попытка не тратится. False — её уже выдали другому."""
    now = utc_naive_now()
    async with get_session() as s:
        mine = await s.scalar(text("SELECT queue_key FROM knowledge_queue WHERE queue_key = :key"
                                   " AND status = 'processing' AND lease = :lease FOR UPDATE"),
                              {"key": item.key, "lease": item.lease})
        if mine:
            await _postpone(s, [item.key], outcome, now, delay)
    return mine is not None


async def fail_item(item: Claimed, reason: str) -> QueueStatus | None:
    """None — строку уже выдали другому обработчику.

    `reason` — короткий код для счётчиков, не текст ошибки: в нём могло бы оказаться содержимое."""
    now = utc_naive_now()
    outcome = after_failure(item.attempts, reason[:40], now)
    async with get_session() as s:
        mine = await s.scalar(text(
            "UPDATE knowledge_queue SET status = :status, outcome = :reason, attempts = :attempts,"
            " retry_at = :retry, started_at = NULL, lease = NULL, updated_at = :now"
            " WHERE queue_key = :key AND status = 'processing' AND lease = :lease RETURNING queue_key"),
            {"status": outcome.status, "reason": outcome.reason, "attempts": outcome.attempts,
             "retry": outcome.retry_at, "now": now, "key": item.key, "lease": item.lease})
    return outcome.status if mine else None
