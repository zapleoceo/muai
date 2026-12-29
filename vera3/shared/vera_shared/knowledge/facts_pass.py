"""Проход правил по истории: ограниченный запуск вручную, без модели и без флагов (`scripts/knowledge_facts_pilot.py`).

Идёт от новых событий к старым, следующий запуск продолжает с того же места. Дошёл до конца или сменилось правило —
следующий начинает сверху и берёт только не разобранное этим правилом. Очередь и `processed_seq` не трогает.
"""
from __future__ import annotations

from collections import Counter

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
from vera_shared.knowledge.extraction import (
    RULE,
    EventContext,
    Question,
    kept_out,
    rule_facts,
)
from vera_shared.knowledge.facts import Fact, FactStatus, move
from vera_shared.knowledge.facts_lock import lock_fact_writes
from vera_shared.knowledge.facts_pass_repo import (
    Run,
    Target,
    close_undone,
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
    restore_replaced,
    save_versions,
    store_facts,
)
from vera_shared.knowledge.facts_sweep import drop_moved_on
from vera_shared.knowledge.intake_repo import load_views
from vera_shared.knowledge.sift import Route, SeenMutations, sift
from vera_shared.knowledge.work_scope import WORK_MEMORY
from vera_shared.timeutil import utc_naive_now

MAX_EVENTS = 2000
BATCH = 100
#: Исходы, после которых событие считается разобранным. Остальные ждут следующего прохода по истории.
EXAMINED = frozenset({"facts", "empty", "noise", "review", "code", "model"})


class NoSuchRun(ValueError):
    """Запуска нет или он уже отменён."""


class PassFailed(RuntimeError):
    """Запуск прервался. Текст исходной ошибки сюда не попадает: в нём параметры запроса, то есть сами факты."""

    def __init__(self, run_id: int | None, kind: str) -> None:
        super().__init__(f"run {run_id}: {kind}")
        self.run_id, self.kind = run_id, kind


def error_kind(error: BaseException) -> str:
    """Вид ошибки и код базы, без значений."""
    state = getattr(getattr(error, "orig", error), "sqlstate", None)
    return f"{type(error).__name__} {state}" if state else type(error).__name__


async def start_run(asked: int, from_id: int | None = None) -> Run:
    """`from_id` передвигает курсор вручную: уже разобранное всё равно не повторится."""
    if not 1 <= asked <= MAX_EVENTS:
        raise ValueError(f"events must be 1..{MAX_EVENTS}")
    async with get_session() as s:
        last, top = await last_run(s), await top_event(s)
        going_on = last is not None and last.rule == RULE and last.next_id > 0
        start = from_id if from_id is not None else last.next_id if last and going_on else top
        return await insert_run(s, RULE, asked, min(start, top), utc_naive_now())


def _judge(head: EventHead | None, target: Target, questions: dict[int, Question | None],
           contexts: dict[int, EventContext]) -> str | None:
    """Почему фактов не будет; None — разбирать правилами."""
    if head is None or head.status in WITHDRAWN_STATUSES:
        return "gone"
    if not isinstance(head, EventView):
        return "closed"
    if head.ref != target.mutation.ref:
        return "changed"
    if head.triage.get(WORK_MEMORY) is True:
        return "work_memory_online"
    question = questions.get(head.row_id)
    if head.row_id in questions and question is None:
        return "no_question"
    if closed := kept_out(head, contexts.get(head.row_id, EventContext()), question):
        return closed
    route = sift(sift_input(head, target.mutation, question is not None and "?" in question.text), SeenMutations()).route
    return {Route.DROP: "noise", Route.REVIEW: "review"}.get(route)


async def _examine(s: AsyncSession, run: Run, targets: list[Target]) -> tuple[Counter[str], list[Target]]:
    is_open = (await load_accounts(s)).is_open
    heads = {h.row_id: h for h in await load_views(s, [t.row_id for t in targets], is_open)}
    views = [h for h in heads.values() if isinstance(h, EventView)]
    questions = await load_questions(s, views, is_open)
    contexts = await load_contexts(s, [v.row_id for v in views])
    by_model = {event_key(*f.source.event) for f in await current_facts(
        s, "f.rule IS NULL AND f.event_key = ANY(CAST(:keys AS varchar[]))", {"keys": [t.key for t in targets]})}
    counts, examined = Counter[str](), []
    for target in targets:
        head = heads.get(target.row_id)
        outcome = _judge(head, target, questions, contexts)
        facts: list[Fact] = []
        if target.key in by_model and (outcome is None or outcome in EXAMINED):
            outcome = "model"
        elif outcome is None and isinstance(head, EventView):
            facts = rule_facts(head, contexts.get(head.row_id, EventContext()), target.mutation,
                               questions.get(head.row_id), run.id)
            outcome = "facts" if facts else "empty"
        if outcome in EXAMINED:
            examined.append(target)
        # Отметку «личное» снимут — событие разберут, а прежний кандидат уходит сразу.
        if outcome == "personal" or (outcome in EXAMINED and outcome != "model"):
            await store_facts(s, target.mutation, facts, run.id)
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
    """Весь ограниченный запуск. Сбой называет запуск и вид ошибки: записанные порции остаются."""
    run: Run | None = None
    try:
        await drop_moved_on()
        run = await start_run(asked, from_id)
        while run.finished_at is None:
            run = await step(run.id)
    except ValueError:
        raise
    except Exception as error:
        raise PassFailed(run.id if run else None, error_kind(error)) from None
    return run


async def undo_run(run_id: int) -> tuple[int, int, int]:
    """→ (снято кандидатов, событий снова ждут прохода, вернулось заменённых). Решённое человеком остаётся."""
    async with get_session() as s:
        await lock_fact_writes(s)
        if await lock_run(s, run_id) is None:
            raise NoSuchRun(run_id)
        waiting = await current_facts(s, "f.run_id = :run AND f.status = 'proposed'", {"run": run_id})
        await save_versions(s, [move(fact, FactStatus.SUPERSEDED) for fact in waiting])
        freed = await close_undone(s, run_id, utc_naive_now())
        back = await restore_replaced(s, run_id)
    return len(waiting), freed, back
