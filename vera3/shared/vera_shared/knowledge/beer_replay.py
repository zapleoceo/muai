"""Принадлежность уже разобранной истории BEER AI и кандидаты по правилам. Только PostgreSQL."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.event_context import load_contexts
from vera_shared.knowledge.events_view import EventView, event_key, sift_input
from vera_shared.knowledge.extraction import UNMARKED_RULE, EventContext, kept_out, rule_facts
from vera_shared.knowledge.facts_lock import lock_fact_writes
from vera_shared.knowledge.facts_pass_repo import top_event
from vera_shared.knowledge.facts_repo import events_with_history, store_facts
from vera_shared.knowledge.intake_repo import load_views, try_lock
from vera_shared.knowledge.queue import Change, Mutation
from vera_shared.knowledge.sift import Route, SeenMutations, sift
from vera_shared.knowledge.work_scope import WORK_MEMORY
from vera_shared.projects.rules import chat_key
from vera_shared.telegram_accounts import telegram_account

PROJECT = "beer-ai"
ACCOUNT = telegram_account("primary")
MAX_ROWS = 200

# Тот же порядок блокировок, что у finish_item. Захваченное воркером событие не меняем.
_ROWS = """
SELECT e.id, e.project, k.event_key, k.seq, k.revision, q.status
FROM events e
JOIN knowledge_events k ON k.event_row_id = e.id AND k.source = e.source AND k.account = e.account
    AND k.event_id = e.source_event_id AND NOT k.retracted
JOIN knowledge_queue q ON q.event_key = k.event_key AND q.seq = k.seq AND q.revision = k.revision
WHERE e.source = 'telegram' AND e.account = :account AND e.triage_status = 'done'
    AND e.id <= :through AND e.project IN ('other', 'news', 'personal', 'beer-ai')
    AND e.metadata->>'chat_id' IN (:chat, :short_chat)
    AND e.metadata->>'chat_kind' = 'group'
    AND e.metadata->>'is_supergroup' = 'true'
    AND e.source_event_id = 'tg:' || (e.metadata->>'chat_id') || ':' || (e.metadata->>'msg_id')
ORDER BY e.id LIMIT :cap"""


class Refused(ValueError):
    """Только фиксированные причины, без идентификаторов и содержимого."""


async def _check(s: AsyncSession, chat_id: int, through: int, *, apply: bool) -> None:
    membership = ProjectMembershipRow
    query = select(membership.project, membership.source).where(
        membership.kind == "chat", membership.key == str(chat_key(chat_id)))
    rows = (await s.execute(query.with_for_update(read=True) if apply else query)).all()
    if rows != [(PROJECT, "owner:beer-ai")]:
        raise Refused("unverified_binding")
    if not (await load_accounts(s)).is_open("telegram", ACCOUNT):
        raise Refused("closed_source")
    if through > await top_event(s):
        raise Refused("authors_not_ready")


def _excluded(view: EventView, chat_id: int) -> bool:
    meta = view.metadata
    return (type(meta.get("chat_id")) is not int
            or meta["chat_id"] not in (chat_id, chat_key(chat_id))
            or meta.get("is_supergroup") is not True
            or meta.get("chat_type", "channel") != "channel"
            or meta.get("telegram_slot", "primary") != "primary"
            or type(meta.get("msg_id")) is not int or meta["msg_id"] <= 0
            or view.triage.get(WORK_MEMORY) is True
            or any(meta.get(k) for k in ("reply_to_msg_id", "external_reply", "in_thread", "in_reply_to")))


async def replay(chat_id: int, through: int, expected: int, *, apply: bool = False) -> Counter[str]:
    """Один ограниченный снимок. Адрес, границу и число строк задаёт оператор после сверки группы."""
    if chat_id >= -(10**12) or through < 1 or not 1 <= expected <= MAX_ROWS:
        raise Refused("invalid_scope")
    if EventContext(PROJECT).topic != "project:beer-ai":
        raise Refused("topic_unavailable")
    async with get_session() as s:
        if apply:
            await lock_fact_writes(s)
            if not await try_lock(s):
                raise Refused("intake_busy")
        else:
            await s.execute(text("SET TRANSACTION READ ONLY"))
        await _check(s, chat_id, through, apply=apply)
        rows = (await s.execute(text(_ROWS + (" FOR UPDATE OF k, q, e" if apply else "")), {
            "account": ACCOUNT, "chat": str(chat_id), "short_chat": str(chat_key(chat_id)),
            "through": through, "cap": expected + 1})).all()
        if len(rows) != expected:
            raise Refused("count_changed")
        if any(row.status == "processing" for row in rows):
            raise Refused("worker_busy")
        known = await events_with_history(s, (row.event_key for row in rows))
        ids = [row.id for row in rows if row.event_key not in known]
        contexts = await load_contexts(s, ids, unmarked_is_work=True)
        allowed = {i for i, c in contexts.items() if not c.personal and c.author is not None}
        accounts = await load_accounts(s)
        views = {v.row_id: v for v in await load_views(s, allowed, accounts.is_open)
                 if isinstance(v, EventView)}
        report = Counter(selected=len(rows), projects=0, candidates=0)
        change = []
        for row in rows:
            view = views.get(row.id)
            if view is None or _excluded(view, chat_id):
                report["protected"] += 1
                continue
            if view.ref.revision != row.revision or event_key(*view.ref.event) != row.event_key:
                raise Refused("stale_revision")
            context = replace(contexts[row.id], project=PROJECT)
            mutation = Mutation(view.ref, Change.NEW, row.seq)
            verdict = sift(sift_input(view, mutation), SeenMutations())
            if kept_out(view, context) or verdict.reason == "ignored_source":
                report["protected"] += 1
                continue
            if row.project != PROJECT:
                change.append(row.id)
            if verdict.route in (Route.DROP, Route.REVIEW):
                continue
            facts = [replace(f, rule=UNMARKED_RULE) for f in rule_facts(view, context, mutation)]
            report["candidates"] += len(facts)
            if apply and facts:
                await store_facts(s, mutation, facts)
        report["projects"] = len(change)
        if apply:
            await _check(s, chat_id, through, apply=True)
            if contexts != await load_contexts(s, ids, unmarked_is_work=True):
                raise Refused("scope_changed")
            if change:
                await s.execute(update(EventRow).where(EventRow.id.in_(change)).values(project=PROJECT))
        return report
