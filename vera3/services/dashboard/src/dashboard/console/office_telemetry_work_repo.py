"""Чтение записанных запусков для «Работы»: отметки времени и имена, без текстов и заголовков."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_agents import AgentDefRow
from vera_shared.db.models_department import DepartmentCallRow as Call
from vera_shared.db.models_department import DepartmentRunRow as Run
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.llm.agent_registry import CATALOG

from dashboard.console.financier.tables import runs_table
from dashboard.console.office_telemetry_timing import agent_label
from dashboard.console.office_telemetry_work import WorkRun, broker_runs, work_rows

MAX_RUNS = 10_000
LOOKBACK = timedelta(days=1)  # a run started before the period may end inside it
_SENT = ("sent", "accepted", "unconfirmed", "done", "error")
_PLACED = "broker: прогон % поставлен%"  # the submission itself, not a sign of work


async def _broker(
    db: AsyncSession, room: str, start: datetime, now: datetime, tasks: dict[str, Any]
) -> tuple[list[WorkRun], int, bool]:
    mark = Event.data["broker_run"]
    state, run_id = mark["state"].as_string(), mark["run_id"].as_integer()
    rows = (
        await db.execute(
            select(Event.task_id, Event.at, Event.agent, Event.fencing_token.label("fence"),
                   state.label("state"), run_id.label("run_id"))
            .where(Event.room == room, Event.kind == "progress",
                   Event.at.between(start - LOOKBACK, now),
                   state.in_(("started", "settled")), run_id.is_not(None))
            .order_by(Event.at.desc(), Event.id.desc()).limit(MAX_RUNS + 1)
        )
    ).all()
    signs = {
        (task_id, fence, agent): at
        for task_id, fence, agent, at in await db.execute(
            select(Event.task_id, Event.fencing_token, Event.agent, func.max(Event.at))
            .where(Event.room == room, Event.kind == "progress",
                   Event.at.between(start - LOOKBACK, now), state.is_(None),
                   Event.text.like("broker: %"), Event.text.not_like(_PLACED))
            .group_by(Event.task_id, Event.fencing_token, Event.agent))
    }
    visible = [row for row in reversed(rows[:MAX_RUNS]) if row.task_id in tasks]
    runs, headless = broker_runs(visible, signs)
    return ([replace(r, agent=agent_label(r.agent)) for r in runs], headless,
            len(rows) > MAX_RUNS)


async def _names(db: AsyncSession, ids: set[str]) -> dict[str, str]:
    rows = await db.execute(select(AgentDefRow.agent_def_id, AgentDefRow.name)
                            .where(AgentDefRow.agent_def_id.in_(ids)).order_by(AgentDefRow.version))
    named = dict(rows.all())
    return {key: agent_label(CATALOG[key][0] if key in CATALOG else named.get(key, key))
            for key in ids}


async def _department(
    db: AsyncSession, room: str, start: datetime, now: datetime, tasks: dict[str, Any]
) -> tuple[list[WorkRun], bool]:
    """A model turn, not the whole event: an event also holds pauses before its next attempt.

    A finished turn holds the model time the Broker returned for its own job, without the queue. The
    moment of the start is not recorded, so the time is drawn from the submission."""
    payload = Run.data["payload"]
    rows = (
        await db.execute(
            select(Run.agent, Call.sent_at, Call.state, Call.latency_ms,
                   payload["task_id"].as_string().label("task_id"),
                   payload["room"].as_string().label("room"))
            .join(Run, Run.id == Call.run_id)
            .where(Call.sent_at.between(start - LOOKBACK, now), Call.state.in_(_SENT),
                   Run.agent.is_not(None))
            .order_by(Call.sent_at.desc()).limit(MAX_RUNS + 1)
        )
    ).all()
    # A turn about a card follows the card: hidden from this dashboard means hidden here too.
    found = [r for r in rows[:MAX_RUNS]
             if r.task_id is None or ((r.room or room) == room and r.task_id in tasks)]
    names = await _names(db, {r.agent for r in found})
    return [WorkRun(names[r.agent], "department", r.sent_at,
                    r.sent_at + timedelta(milliseconds=r.latency_ms)
                    if r.state == "done" and r.latency_ms else None) for r in found], len(rows) > MAX_RUNS


async def _financier(
    db: AsyncSession, start: datetime, now: datetime
) -> tuple[list[WorkRun], bool]:
    connection = await db.connection()
    if not await connection.run_sync(lambda c: inspect(c).has_table(runs_table.name)):
        return [], False
    t = runs_table.c
    rows = (await db.execute(
        select(t.started_at, t.finished_at).where(t.finished_at >= start, t.started_at <= now)
        .order_by(t.finished_at.desc()).limit(MAX_RUNS + 1))).all()
    name = CATALOG["finance"][0]
    return ([WorkRun(name, "financier", r.started_at, r.finished_at) for r in rows[:MAX_RUNS]],
            len(rows) > MAX_RUNS)


async def work_data(
    db: AsyncSession, room: str, start: datetime, now: datetime, tasks: dict[str, Any]
) -> dict[str, Any]:
    broker, headless, broker_cut = await _broker(db, room, start, now, tasks)
    turns, turns_cut = await _department(db, room, start, now, tasks)
    passes, passes_cut = await _financier(db, start, now)
    return {
        "agents": work_rows([*broker, *turns, *passes], start, now),
        "missing_starts": headless,
        "truncated": broker_cut or turns_cut or passes_cut,
    }
