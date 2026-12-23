"""План и факт одной карточки: срок по частям, подтверждённая работа, токены и чего в данных нет."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.room.personal import is_personal

from dashboard.console import card_accounting_repo as repo
from dashboard.console.card_clock import (
    FINAL,
    card_spans,
    clip,
    first_plan,
    partition,
    total,
)
from dashboard.console.card_tokens import (
    QA,
    RUN,
    STAGES,
    Receipt,
    stage_of,
    token_rows,
    token_total,
)
from dashboard.console.office_telemetry_timing import STARTS, agent_label, at_iso
from dashboard.console.office_telemetry_work import BrokerMark, WorkRun, broker_runs

EARLY = timedelta(days=1)  # a picture is read before its input reaches the Inbox
Row = dict[str, Any]


def _iso(at: datetime | None) -> str | None:
    return at_iso(at) if at else None


def _runs(events: Iterable[Any]) -> list[WorkRun]:
    marks = [BrokerMark(e.task_id, e.at, e.agent, e.fence, e.run_state, e.run_id, e.work, e.principal)
             for e in events if e.run_state in ("started", "settled") and e.run_id is not None]
    return broker_runs(marks, {})[0]


def _rework_since(events: Iterable[Any], receipts: Iterable[Receipt]) -> datetime | None:
    refused = [e.at for e in events if e.kind == "qa_rejected"]
    failed = [r.at for r in receipts if r.operation == RUN and not r.success]
    return min([*refused, *failed], default=None)


def _work(runs: list[WorkRun], since: datetime | None, start: datetime, end: datetime) -> list[Row]:
    """Overlapping runs of one agent are counted once. Two agents at the same time are two works."""
    grouped: dict[tuple[str, str], list] = defaultdict(list)
    for run in runs:
        if run.work:
            grouped[agent_label(run.agent), stage_of(RUN, run.start, since)] += clip(run.work, start, end)
    return [{"agent": agent, "stage": stage, "seconds": round(total(spans).total_seconds())}
            for (agent, stage), spans in sorted(grouped.items())]


def _missing(events: list[Any], runs: list[WorkRun], receipts: list[Receipt]) -> list[Row]:
    """What the records cannot tell. Each line makes the sums a lower bound, never a zero."""
    seen = {agent_label(run.agent) for run in runs}
    silent = {agent_label(e.agent) for e in events if e.kind in STARTS and e.agent} - seen
    found: list[Row] = [{"kind": "session", "agent": agent} for agent in sorted(silent)]
    counts = {
        "bounds": sum(not run.work for run in runs),
        "receipts": len(runs) - len({r.key for r in receipts if r.operation == RUN}),
        "counters": sum(not r.counted for r in receipts),
        "review": int(any(e.kind == "qa_running" for e in events)
                      and not any(stage_of(r.operation, r.at, None) == QA for r in receipts)),
    }
    return found + [{"kind": kind, "count": count} for kind, count in counts.items() if count > 0]


def measure(card: Any, events: list[Any], received: datetime | None, receipts: list[Receipt],
            now: datetime) -> Row:
    """`closed_at` is the last recorded closing. A card closed without a mark has an unknown term."""
    ended = next((e.at for e in reversed(events) if e.kind in FINAL), None) if card.status in FINAL else None
    end = ended if card.status in FINAL else now
    start = min(received or card.created_at, card.created_at)
    runs, since = _runs(events), _rework_since(events, receipts)
    known_end = end if end is not None and end >= start else None
    parts: Row = {}
    if known_end is not None:
        spans = card_spans(events, card.created_at, known_end, card.lease_until)
        spans["work"] = [span for run in runs for span in run.work]
        parts = {name: round(value.total_seconds()) for name, value in partition(spans, start, known_end).items()}
        if card.created_at > start:  # nobody owns the time before the card, so no mark covers it
            intake = min(round((card.created_at - start).total_seconds()), parts.get("unknown", 0))
            parts["unknown"] = parts.get("unknown", 0) - intake
            parts["intake"] = intake
    work = _work(runs, since, start, known_end or now)
    missing = _missing(events, runs, receipts)
    kinds = {m["kind"] for m in missing}
    seconds = sum(row["seconds"] for row in work) if work else None
    partial = bool(kinds & {"session", "bounds"})
    plan = first_plan(events, card.estimate_hours)
    tokens = token_rows(receipts, since)
    return {
        "task_id": card.task_id, "project": card.project, "personal": is_personal(card), "status": card.status,
        "plan": plan and {"hours": plan.hours, "at": _iso(plan.at), "session": plan.session, "kind": plan.kind,
                          "agent": agent_label(plan.agent) if plan.agent else None,
                          "late_seconds": round(plan.late.total_seconds())},
        "received_at": _iso(received), "created_at": at_iso(card.created_at), "closed_at": _iso(ended),
        "term_seconds": None if known_end is None else round((known_end - start).total_seconds()),
        "parts": [{"id": name, "seconds": value} for name, value in parts.items() if value],
        "work": {"seconds": seconds, "partial": partial, "rows": work},
        "deviation_seconds": (seconds - round(plan.hours * 3600)
                              if plan and seconds is not None and not partial and card.status == "done" else None),
        "tokens": {**token_total(tokens), "partial": bool(kinds - {"bounds"}),
                   "rows": sorted(tokens, key=lambda r: STAGES.index(r["stage"]))},
        "missing": missing,
    }


async def measure_cards(db: AsyncSession, room: str, cards: list[Any], now: datetime) -> list[Row]:
    if not cards:
        return []
    ids = [card.task_id for card in cards]
    marks = await repo.read_marks(db, room, ids, now)
    inputs = await repo.read_inputs(db, room, ids)
    received: dict[str, datetime] = {}
    for row in inputs:
        if row.received_at:
            received[row.task_id] = min(received.get(row.task_id, row.received_at), row.received_at)
    since = min([*(card.created_at for card in cards), *received.values()]) - EARLY
    receipts = await repo.read_receipts(db, room, ids, inputs, now, since)
    return [measure(card, marks.get(card.task_id, []), received.get(card.task_id),
                    receipts.get(card.task_id, []), now) for card in cards]


async def card_accounting(db: AsyncSession, room: str, task_id: str, now: datetime) -> Row | None:
    card = await repo.read_card(db, room, task_id)
    return (await measure_cards(db, room, [card], now))[0] if card else None
