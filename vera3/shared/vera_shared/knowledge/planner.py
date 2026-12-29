"""Что записать в очередь по пачке событий: новые состояния и строки. Чистая логика, пишет `intake_repo`."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime

from vera_shared.knowledge.events_view import (
    READY_STATUSES,
    WITHDRAWN_STATUSES,
    EventHead,
    EventView,
    event_key,
    sift_input,
)
from vera_shared.knowledge.queue import (
    Change,
    EventState,
    Mutation,
    QueueStatus,
    SourceRef,
    next_mutation,
    priority,
    state_after,
)
from vera_shared.knowledge.sift import Route, SeenMutations, Verdict, sift
from vera_shared.knowledge.work_quotes import has_quotes

Pair = tuple[str, str]


@dataclass(frozen=True)
class Tracked:
    """Событие, которое очередь уже знает. `row_id` пуст, когда строки events под этим ключом больше нет."""
    source: str
    account: str | None
    event_id: str
    row_id: int | None
    state: EventState
    # Initial revision was deliberately prefiltered and never queued.
    unqueued_initial: bool = False

    @property
    def key(self) -> str:
        return event_key(self.source, self.account, self.event_id)


@dataclass(frozen=True)
class QueueItem:
    event_key: str
    mutation: Mutation
    route: str
    reason: str
    priority: int
    status: QueueStatus


@dataclass
class Plan:
    tracked: dict[str, Tracked] = field(default_factory=dict)
    items: list[QueueItem] = field(default_factory=list)
    closed: Counter[Pair] = field(default_factory=Counter)
    counts: Counter[str] = field(default_factory=Counter)


class _Planner:
    def __init__(self, known: Iterable[Tracked], is_open: Callable[[str, str], bool],
                 now: datetime, answers: frozenset[int]) -> None:
        self.known = {t.key: t for t in known}
        self.by_row = {t.row_id: t.key for t in self.known.values() if t.row_id is not None}
        self.is_open, self.now, self.plan, self.answers = is_open, now, Plan(), answers

    def _save(self, tracked: Tracked) -> None:
        old = self.known.get(tracked.key)
        if old is not None and self.by_row.get(old.row_id) == tracked.key:
            del self.by_row[old.row_id]
        self.known[tracked.key] = self.plan.tracked[tracked.key] = tracked
        if tracked.row_id is not None:
            self.by_row[tracked.row_id] = tracked.key

    def _retract(self, tracked: Tracked, row_id: int | None) -> None:
        """Отзыв ставится по известной ревизии: текста скрытого или удалённого события здесь уже может не быть."""
        ref = SourceRef(tracked.source, tracked.account, tracked.event_id, tracked.state.revision)
        mutation = next_mutation(tracked.state, ref, retracted=True)
        if mutation is None:
            if tracked.row_id != row_id:
                self._save(replace(tracked, row_id=row_id))
            return
        self._save(replace(tracked, row_id=row_id, state=state_after(mutation), unqueued_initial=False))
        score = priority(Change.RETRACTED, importance=None, decision=False, occurred_at=self.now, now=self.now)
        self.plan.items.append(QueueItem(tracked.key, mutation, Route.RULES, "retracted", score,
                                         QueueStatus.PENDING))
        self.plan.counts["retracted"] += 1

    def gone(self, row_id: int) -> None:
        if key := self.by_row.get(row_id):
            self._retract(self.known[key], None)

    def event(self, view: EventHead) -> None:
        withdrawn = view.status in WITHDRAWN_STATUSES
        if not withdrawn and view.status not in READY_STATUSES:
            self.plan.counts["deferred"] += 1
            return
        if not view.source.strip() or not view.event_id.strip():
            self.plan.counts["invalid"] += 1
            return
        key = event_key(view.source, view.account, view.event_id)
        if self.by_row.get(view.row_id, key) != key:
            self.gone(view.row_id)
        tracked = self.known.get(key)
        if withdrawn:
            if tracked is not None:
                self._retract(tracked, view.row_id)
        elif not self.is_open(view.source, view.scope):
            self.plan.closed[(view.source, view.scope)] += 1
            self.plan.counts["closed"] += 1
        elif isinstance(view, EventView):
            self._queue(view, view.ref, tracked)
        else:
            # Изменилось, пока читали: запись об этом уже в журнале, событие придёт следующим проходом.
            self.plan.counts["deferred"] += 1

    def _unchanged(self, view: EventView, tracked: Tracked | None) -> None:
        if tracked is not None and tracked.row_id != view.row_id:
            self._save(replace(tracked, row_id=view.row_id))
        self.plan.counts["unchanged"] += 1

    def _queue(self, view: EventView, ref: SourceRef, tracked: Tracked | None) -> None:
        mutation = next_mutation(tracked.state if tracked else None, ref, retracted=False)
        replay = mutation is None
        if mutation is None:
            if tracked is None or not tracked.unqueued_initial:
                self._unchanged(view, tracked)
                return
            # The initial event may acquire a decision signal on a legitimate journal/archive replay.
            # The durable marker proves it was never queued: materialize the same mutation, not a new revision.
            mutation = Mutation(ref, Change.NEW, tracked.state.seq)
        verdict = sift(sift_input(view, mutation, view.row_id in self.answers), SeenMutations())
        fresh = Tracked(ref.source, ref.account, ref.event_id, view.row_id, state_after(mutation))
        if tracked is None or replay:
            if no_fact_candidate(view, verdict):
                # Keep the source index for replies, history passes, edits and retractions.
                if replay:
                    self._unchanged(view, tracked)
                else:
                    self._save(replace(fresh, unqueued_initial=True))
                    self.plan.counts["prefiltered"] += 1
                return
            if replay and not verdict.keep:
                # No newly eligible candidate: keep the initial revision unqueued.
                self._unchanged(view, tracked)
                return
        score = priority(mutation.change, importance=view.core_importance, decision=verdict.decision,
                         occurred_at=view.occurred_at, now=self.now)
        self._save(fresh)
        self.plan.items.append(QueueItem(
            fresh.key, mutation, verdict.route, verdict.reason, score,
            QueueStatus.PENDING if verdict.keep else QueueStatus.SKIPPED))
        self.plan.counts["queued" if verdict.keep else "sifted"] += 1


def no_fact_candidate(view: EventView, verdict: Verdict) -> bool:
    """Only plain new rule-only traffic without any fact signal is provably empty today.

    Keep decision/answer/money/importance/model/review routes, all transcript or reply context,
    and explicit drop audit. Rule extraction only produces decisions or answers; manual history
    still sees the indexed source. Never apply this shortcut to an edit or retraction.
    """
    return (verdict.route is Route.RULES and verdict.reason in {"kept", "short", "service"}
            and not has_quotes(view) and not view.transcript
            and not any(view.metadata.get(mark) for mark in
                        ("reply_to_msg_id", "external_reply", "in_thread", "in_reply_to")))


def plan_batch(row_ids: Iterable[int], views: Iterable[EventHead], known: Iterable[Tracked],
               is_open: Callable[[str, str], bool], now: datetime,
               answers: frozenset[int] = frozenset()) -> Plan:
    """`row_ids` — о каких строках речь; для которых нет `views`, событие удалено. `answers` — ответы на вопросы.

    Закрытый источник ничего не ставит, но отзыв проходит всегда: он только снимает."""
    planner = _Planner(known, is_open, now, answers)
    found = {view.row_id: view for view in views}
    for row_id in dict.fromkeys(row_ids):
        view = found.get(row_id)
        if view is None:
            planner.gone(row_id)
        else:
            planner.event(view)
    return planner.plan
