"""План и факт одной карточки: срок по частям, подтверждённая работа, токены и чего в данных нет."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.room.personal import is_personal
from vera_shared.room.run_spans import pause_spans
from vera_shared.room.work_law import clip, split, total, union, without

from dashboard.console import card_accounting_repo as repo
from dashboard.console.card_clock import (
    FINAL,
    Span,
    card_spans,
    first_plan,
    partition,
)
from dashboard.console.card_coverage import (
    WAITS,
    Coverage,
    cover,
    holding_row,
    holdings,
    within,
)
from dashboard.console.card_sessions import (
    SessionRun,
    WorkSpan,
    dated,
    session_runs,
    without_tokens,
)
from dashboard.console.card_tokens import (
    PM,
    QA,
    RUN,
    STAGES,
    Receipt,
    stage_of,
    token_rows,
    token_total,
)
from dashboard.console.office_telemetry_timing import agent_label, at_iso
from dashboard.console.office_telemetry_work import BrokerMark, WorkRun, broker_runs

EARLY = timedelta(days=1)  # a picture is read before its input reaches the Inbox
PM_SOURCE = "office_pm:"  # the reference of a card whose brief was written by PM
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


def _work(runs: list[WorkRun], since: datetime | None, start: datetime, end: datetime) -> list[WorkSpan]:
    """Overlapping runs of one agent are counted once, in the stage of the earlier run. Two agents are two works."""
    taken: dict[str, list[Span]] = defaultdict(list)
    found: list[WorkSpan] = []
    for run in sorted(runs, key=lambda r: r.start):
        if run.work:
            agent, stage = agent_label(run.agent), stage_of(RUN, run.start, since, run.stage)
            own = without(union(clip(run.work, start, end)), taken[agent])
            # An empty piece keeps the row of a run without duration: a known zero is not an unknown.
            found += [WorkSpan(agent, stage, run.session, *piece) for piece in own or [(start, start)]]
            taken[agent] = union([*taken[agent], *own])
    return found


def _work_rows(spans: Iterable[WorkSpan]) -> list[Row]:
    grouped: dict[tuple[str, str], timedelta] = defaultdict(timedelta)
    for span in spans:
        grouped[span.agent, span.stage] += span.end - span.start
    return [{"agent": agent, "stage": stage, "seconds": round(spent.total_seconds())}
            for (agent, stage), spent in sorted(grouped.items())]


def _unpaid(stage: str, role: str, worked: bool, receipts: list[Receipt], turns: list[Any]) -> int:
    """Requests of a role without a linked receipt. `worked` is a trace of the role that names no request."""
    kept = {r.key for r in receipts if stage_of(r.operation, r.at, None) == stage}
    lost = sum(f"job:{turn.job_id}" not in kept for turn in turns if turn.agent == role)
    return lost or int(worked and not kept)


def _gaps(covers: list[Coverage], runs: list[WorkRun], sessions: list[SessionRun]) -> list[Row]:
    """`session`: an unfinished run or a holding without any report. `unmarked`: a report that leaves a part of it."""
    brokers = {agent_label(run.agent) for run in runs}
    silent = {agent_label(run.agent) for run in sessions if run.end is None}
    silent |= {c.holding.agent for c in covers if not c.reported} - brokers
    partial = {c.holding.agent for c in covers if not c.full} - silent
    return [{"kind": kind, "agent": agent} for kind, agents in (("session", silent), ("unmarked", partial))
            for agent in sorted(agents)]


def _missing(card: Any, events: list[Any], runs: list[WorkRun], sessions: list[SessionRun],
             receipts: list[Receipt], turns: list[Any], shared: set[str], covers: list[Coverage]) -> list[Row]:
    """What the records cannot tell. Each line makes the sums a lower bound, never a zero. `overlap` alone may
    make the tokens too big: a part of them may be in the tokens of another card too."""
    numbers = {e.run_id for e in events if e.run_state in ("started", "settled") and e.run_id is not None}
    briefed = any(isinstance(ref, dict) and str(ref.get("ref")).startswith(PM_SOURCE) for ref in card.refs or ())
    counts = {
        "bounds": len(numbers) - sum(bool(run.work) for run in runs),
        "receipts": len({f"run:{number}" for number in numbers} - {r.key for r in receipts}),
        "usage": without_tokens(sessions, receipts),
        "overlap": sum(not shared.isdisjoint(run.keys) for run in sessions),
        "counters": sum(not r.counted for r in receipts),
        "cache_write": sum(r.cache_apart for r in receipts),
        "pm": _unpaid(PM, "pm", briefed, receipts, turns),
        "review": _unpaid(QA, "otk", any(e.kind == "qa_running" for e in events), receipts, turns),
    }
    return _gaps(covers, runs, sessions) + [{"kind": kind, "count": count} for kind, count in counts.items() if count > 0]


def measure(card: Any, events: list[Any], received: datetime | None, receipts: list[Receipt],
            turns: list[Any], now: datetime, shared: set[str]) -> Row:
    """`closed_at` is the last recorded closing. A card closed without a mark has an unknown term. `spans` stay inside the server."""
    ended = next((e.at for e in reversed(events) if e.kind in FINAL), None) if card.status in FINAL else None
    end = ended if card.status in FINAL else now
    start = min(received or card.created_at, card.created_at)
    broker, sessions, since = _runs(events), session_runs(events), _rework_since(events, receipts)
    receipts = dated(receipts, sessions)
    known_end = end if end is not None and end >= start else None
    held = holdings(events, known_end or now, card.lease_until if known_end else None)
    runs = [within(run, held) for run in [*broker, *(session.work for session in sessions)]]
    parts: Row = {}
    waits: list[Span] = []
    if known_end is not None:
        spans = card_spans(events, card.created_at, known_end, card.lease_until)
        waits = [span for layer in WAITS for span in spans.get(layer, ())]
        spans["work"] = [span for run in runs for span in run.work]
        parts = {name: round(value.total_seconds()) for name, value in partition(spans, start, known_end).items()}
        if card.created_at > start:  # nobody owns the time before the card, so no mark covers it
            intake = min(round((card.created_at - start).total_seconds()), parts.get("unknown", 0))
            parts["unknown"] = parts.get("unknown", 0) - intake
            parts["intake"] = intake
    done = _work(runs, since, start, known_end or now)
    work = _work_rows(done)
    paused = split(((s.start, s.end) for s in done), pause_spans(events, known_end or now)).conflict
    covers = [cover(holding, runs, waits) for holding in held]
    missing = _missing(card, events, broker, sessions, receipts, turns, shared, covers)
    kinds = {m["kind"] for m in missing}
    seconds = sum(row["seconds"] for row in work) if work else None
    partial = bool(kinds & {"session", "unmarked", "bounds"})
    plan = first_plan(events, card.estimate_hours)
    tokens = token_rows(receipts, since, shared)
    return {
        "task_id": card.task_id, "project": card.project, "personal": is_personal(card), "status": card.status,
        "plan": plan and {"hours": plan.hours, "at": _iso(plan.at), "session": plan.session, "kind": plan.kind,
                          "agent": agent_label(plan.agent) if plan.agent else None,
                          "late_seconds": round(plan.late.total_seconds())},
        "received_at": _iso(received), "created_at": at_iso(card.created_at), "closed_at": _iso(ended),
        "term_seconds": None if known_end is None else round((known_end - start).total_seconds()),
        "parts": [{"id": name, "seconds": value} for name, value in parts.items() if value],
        "work": {"seconds": seconds, "partial": partial, "rows": work},
        "paused_seconds": round(total(paused).total_seconds()),
        "holding": holding_row(covers),
        "deviation_seconds": (seconds - round(plan.hours * 3600)
                              if plan and seconds is not None and not partial and card.status == "done" else None),
        "tokens": {**token_total(tokens), "partial": bool(kinds - {"bounds", "overlap"}), "uncertain": "overlap" in kinds,
                   "rows": sorted(tokens, key=lambda r: STAGES.index(r["stage"]))},
        "missing": missing,
        "spans": done,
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
    turns = await repo.read_turns(db, room, ids, now, since)
    shared = await repo.read_shared_receipts(db, room, marks, now)
    return [measure(card, marks.get(card.task_id, []), received.get(card.task_id),
                    receipts.get(card.task_id, []), turns.get(card.task_id, []), now, shared) for card in cards]


async def card_accounting(db: AsyncSession, room: str, task_id: str, now: datetime) -> Row | None:
    card = await repo.read_card(db, room, task_id)
    if card is None:
        return None
    [row] = await measure_cards(db, room, [card], now)
    return {key: value for key, value in row.items() if key != "spans"}
