"""Проход правил по истории: ограниченный запуск вручную, без модели и без флагов (`scripts/knowledge_facts_pilot.py`).

Идёт от новых событий к старым, следующий запуск продолжает с того же места. Дошёл до конца или сменилось правило —
следующий начинает сверху и берёт только не разобранное этим правилом. Очередь и `processed_seq` не трогает.
"""
from __future__ import annotations

from collections import Counter

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.answers import load_questions
from vera_shared.knowledge.event_context import load_contexts
from vera_shared.knowledge.events_view import (
    WITHDRAWN_STATUSES,
    EventHead,
    EventView,
    event_key,
    sift_input,
)
from vera_shared.knowledge.extraction import RULE, EventContext, Question, rule_facts
from vera_shared.knowledge.facts import Fact, FactStatus, move
from vera_shared.knowledge.facts_lock import lock_fact_writes
from vera_shared.knowledge.facts_pass_repo import (
    Run,
    Target,
    close_undone,
    forget_events,
    insert_run,
    last_run,
    lock_run,
    mark_examined,
    next_targets,
    save_progress,
    top_event,
)
from vera_shared.knowledge.facts_repo import (
    current_facts,
    retract_facts,
    save_versions,
    store_facts,
    supersede_before,
)
from vera_shared.knowledge.intake_repo import load_views
from vera_shared.knowledge.queue import Change, Mutation, SourceRef
from vera_shared.knowledge.sift import Route, SeenMutations, sift
from vera_shared.timeutil import utc_naive_now

MAX_EVENTS = 2000
BATCH = 100
#: Исходы, после которых событие считается разобранным. Остальные ждут следующего прохода по истории.
EXAMINED = frozenset({"facts", "empty", "noise", "review", "model"})
_MOVED_ON = "(e.retracted OR f.seq < e.seq)"
_NO_QUESTION = ("f.question_key IS NOT NULL AND (qe.event_key IS NULL OR qe.retracted"
                " OR qe.revision <> f.question_revision)")


class NoSuchRun(ValueError):
    """Запуска нет или он уже отменён."""


async def start_run(asked: int, from_id: int | None = None) -> Run:
    """`from_id` передвигает курсор вручную: уже разобранное всё равно не повторится."""
    if not 1 <= asked <= MAX_EVENTS:
        raise ValueError(f"events must be 1..{MAX_EVENTS}")
    async with get_session() as s:
        last, top = await last_run(s), await top_event(s)
        going_on = last is not None and last.rule == RULE and last.next_id > 0
        start = from_id if from_id is not None else last.next_id if last and going_on else top
        return await insert_run(s, RULE, asked, min(start, top), utc_naive_now())


async def drop_moved_on() -> int:
    """Снимает факты, чьё событие отозвано или изменилось либо чей вопрос пропал. → сколько снято."""
    async with get_session() as s:
        await lock_fact_writes(s)
        moved = await current_facts(s, _MOVED_ON, {})
        dropped = 0
        for source in {fact.source.event: fact.source for fact in moved}.values():
            dropped += await _drop_event(s, source)
        orphans = await current_facts(s, _NO_QUESTION, {})
        # Строка события раньше строк фактов, как везде: иначе взаимная блокировка с решением человека.
        await forget_events(s, [_key(fact) for fact in orphans])
        await save_versions(s, [move(fact, FactStatus.SUPERSEDED) for fact in orphans])
    return dropped + len(orphans)


async def _drop_event(s: AsyncSession, source: SourceRef) -> int:
    key = event_key(*source.event)
    row = (await s.execute(text("SELECT seq, retracted FROM knowledge_events WHERE event_key = :key FOR UPDATE"),
                           {"key": key})).one()
    if row[1]:
        return len(await retract_facts(s, Mutation(source, Change.RETRACTED, row[0])))
    return await supersede_before(s, key, row[0])


def _judge(head: EventHead | None, target: Target, questions: dict[int, Question | None]) -> str | None:
    """Почему фактов не будет; None — разбирать правилами."""
    if head is None or head.status in WITHDRAWN_STATUSES:
        return "gone"
    if not isinstance(head, EventView):
        return "closed"
    if head.ref != target.mutation.ref:
        return "changed"
    question = questions.get(head.row_id)
    if head.row_id in questions and question is None:
        return "no_question"
    route = sift(sift_input(head, target.mutation, question is not None), SeenMutations()).route
    return {Route.DROP: "noise", Route.REVIEW: "review"}.get(route)


async def _examine(s: AsyncSession, run: Run, targets: list[Target]) -> tuple[Counter[str], list[Target]]:
    is_open = (await load_accounts(s)).is_open
    heads = {h.row_id: h for h in await load_views(s, [t.row_id for t in targets], is_open)}
    views = [h for h in heads.values() if isinstance(h, EventView)]
    questions = await load_questions(s, views, is_open)
    contexts = await load_contexts(s, [v.row_id for v in views])
    by_model = {_key(f) for f in await current_facts(
        s, "f.rule IS NULL AND f.event_key = ANY(CAST(:keys AS varchar[]))", {"keys": [t.key for t in targets]})}
    counts, examined = Counter[str](), []
    for target in targets:
        head = heads.get(target.row_id)
        outcome = _judge(head, target, questions)
        facts: list[Fact] = []
        if target.key in by_model and (outcome is None or outcome in EXAMINED):
            outcome = "model"
        elif outcome is None and isinstance(head, EventView):
            facts = rule_facts(head, contexts.get(head.row_id, EventContext()), target.mutation,
                               questions.get(head.row_id), run.id)
            outcome = "facts" if facts else "empty"
        if outcome in EXAMINED:
            examined.append(target)
            if outcome != "model":
                await store_facts(s, target.mutation, facts)
        counts[outcome or "empty"] += 1
        counts["candidates"] += len(facts)
    return counts, examined


async def step(run_id: int) -> Run:
    """Порция: факты, отметки, курсор и счётчики одной транзакцией. Обрыв теряет только незаписанную порцию."""
    async with get_session() as s:
        await lock_fact_writes(s)
        run = await lock_run(s, run_id)
        if run is None:
            raise NoSuchRun(run_id)
        left = run.asked - run.counts["events"]
        targets = await next_targets(s, run.rule, run.next_id, min(BATCH, left))
        counts, examined = await _examine(s, run, targets)
        await mark_examined(s, examined, run.rule, run.id)
        counts["events"] = len(targets)
        total = run.counts + counts
        ended = len(targets) < min(BATCH, left)
        next_id = 0 if ended else targets[-1].row_id - 1
        finished = utc_naive_now() if ended or total["events"] >= run.asked else None
        await save_progress(s, run.id, next_id, total, finished)
    return Run(run.id, run.rule, run.asked, run.from_id, next_id, total, run.started_at, finished)


async def run_pass(asked: int, from_id: int | None = None) -> Run:
    """Весь ограниченный запуск."""
    await drop_moved_on()
    run = await start_run(asked, from_id)
    while run.finished_at is None:
        run = await step(run.id)
    return run


async def undo_run(run_id: int) -> tuple[int, int]:
    """→ (снято непроверенных кандидатов, событий снова ждут прохода). Решённое человеком остаётся."""
    async with get_session() as s:
        await lock_fact_writes(s)
        if await lock_run(s, run_id) is None:
            raise NoSuchRun(run_id)
        waiting = await current_facts(s, "f.run_id = :run AND f.status = 'proposed'", {"run": run_id})
        await save_versions(s, [move(fact, FactStatus.SUPERSEDED) for fact in waiting])
        freed = await close_undone(s, run_id, utc_naive_now())
    return len(waiting), freed


def _key(fact: Fact) -> str:
    return event_key(*fact.source.event)
