"""Чтение для учёта по карточкам: отметки журнала, приём и квитанции. Без текстов и заголовков."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy import BigInteger, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from vera_shared.db.models import UsageLogRow as Call
from vera_shared.db.models_department import DepartmentCallRow as Turn
from vera_shared.db.models_department import DepartmentRunRow as Run
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.room.owner_block import SNOOZE_ACTION
from vera_shared.room.run_spans import run_number, work_spans
from vera_shared.room.session_runs import FIELD as SESSION_RUN
from vera_shared.room.session_runs import KIND as RUN_KIND

from dashboard.console.card_clock import FINAL
from dashboard.console.card_sessions import SpentRun, session_runs, shared_runs
from dashboard.console.card_tokens import OPERATIONS, RUN, Receipt

_CARD = (Task.room, Task.task_id, Task.status, Task.project, Task.personal, Task.refs, Task.created_at,
         Task.lease_until, Task.estimate_hours)
ROLES = ("pm", "otk")
_ONE_EVENT = ("media_vision", "rel_verify")


async def read_card(db: AsyncSession, room: str, task_id: str) -> Any | None:
    return (await db.execute(select(*_CARD).where(Task.room == room, Task.task_id == task_id))).one_or_none()


async def closed_cards(db: AsyncSession, room: str, start: datetime, now: datetime,
                       limit: int) -> tuple[list[Any], bool]:
    """Cards that are closed now and were closed for the last time in the period, the latest first."""
    ended = (select(Event.task_id, func.max(Event.at).label("at"))
             .where(Event.room == room, Event.kind.in_(FINAL), Event.at.between(start, now))
             .group_by(Event.task_id).subquery())
    rows = (await db.execute(
        select(*_CARD).join(ended, ended.c.task_id == Task.task_id)
        .where(Task.room == room, Task.status.in_(FINAL))
        .order_by(ended.c.at.desc(), Task.task_id).limit(limit + 1))).all()
    return list(rows[:limit]), len(rows) > limit


async def read_marks(db: AsyncSession, room: str, ids: Iterable[str], now: datetime) -> dict[str, list[Any]]:
    data, run, session_run = Event.data, Event.data["broker_run"], Event.data[SESSION_RUN]
    estimate = data["estimate_hours"].as_string()
    rows = await db.execute(
        select(Event.id, Event.task_id, Event.at, Event.kind, Event.agent, Event.session, Event.fencing_token.label("fence"),
               data["by"].as_string().label("by"), data["action"].as_string().label("action"),
               data["until"].as_string().label("until"), data["until_seconds"].label("wait_s"),
               data["decision_owner"].as_string().label("decision_owner"), data["qid"].label("qid"),
               data["status"].as_string().label("status"), data["estimate_hours"].label("estimate_hours"),
               data["previous_estimate_hours"].label("previous_hours"), data["ci_span"].label("ci_span"),
               run["state"].as_string().label("run_state"), run["run_id"].as_string().label("run_id"),
               run["principal"].as_string().label("principal"), run["work"].label("work"),
               session_run.label("session_run"),
               func.coalesce(data["to_instance"].as_string(), data["instance_id"].as_string(),
                             data["executor_id"].as_string()).label("taker"))  # office_accept names the instance so
        .where(Event.room == room, Event.task_id.in_(tuple(ids)), Event.at <= now, Event.kind != "heartbeat",
               or_(Event.kind != "metadata_updated", estimate.is_not(None),
                   session_run["state"].as_string().is_not(None)),
               or_(Event.kind != "watchdog_action", data["action"].as_string() == SNOOZE_ACTION))
        .order_by(Event.task_id, Event.at, Event.id))
    marks: dict[str, list[Any]] = defaultdict(list)
    for row in rows:
        mark = SimpleNamespace(**row._mapping)
        mark.work, mark.run_id = work_spans(mark.work), run_number(mark.run_id)
        mark.ci = next(iter(work_spans([mark.ci_span] if mark.ci_span else None)), None)
        marks[row.task_id].append(mark)
    return marks


async def read_spent_runs(db: AsyncSession, room: str, agents: Iterable[str], since: datetime,
                          now: datetime) -> list[SpentRun]:
    """Finished runs with tokens on every card of the room, the personal ones too: a neighbour may be one."""
    began, mark = aliased(Event), Event.data[SESSION_RUN]
    named = mark["run_id"].as_string()
    # A spoiled number is no run. Without the check the cast fails the whole query on PostgreSQL.
    whole = case((named.regexp_match("^[0-9]{1,18}$"), cast(named, BigInteger)))
    rows = await db.execute(
        select(began.id, Event.task_id, Event.agent, mark["instance"].as_string().label("instance"),
               began.at.label("start"), Event.at.label("end"), mark["usage"].label("usage"))
        .join(began, began.id == whole)
        .where(Event.room == room, Event.kind == RUN_KIND, Event.agent.in_(tuple(agents)),
               mark["state"].as_string() == "stop", Event.at.between(since, now)))
    return [SpentRun(row.id, row.task_id, row.agent, row.instance, row.start, row.end) for row in rows if row.usage]


async def read_shared_receipts(db: AsyncSession, room: str, marks: Mapping[str, list[Any]],
                               now: datetime) -> set[str]:
    """Receipt keys of the runs in `marks` whose tokens may be in the tokens of another card too."""
    spent = [run for events in marks.values() for run in session_runs(events) if run.end and run.parts]
    if not spent:
        return set()
    shared = shared_runs(await read_spent_runs(
        db, room, {run.agent for run in spent}, min(run.start for run in spent), now))
    return {key for run in spent if run.number in shared for key in run.keys}


async def read_inputs(db: AsyncSession, room: str, ids: Iterable[str]) -> list[Any]:
    """Inputs of the cards. The Inbox belongs to the Office room only."""
    if room != office_room():
        return []
    return list((await db.execute(
        select(Inbox.id, Inbox.source_kind, Inbox.source_ref, Inbox.received_at, Inbox.task_id)
        .where(Inbox.task_id.in_(tuple(ids))))).all())


async def read_receipts(db: AsyncSession, room: str, ids: Iterable[str], inputs: Iterable[Any],
                        now: datetime, since: datetime | None = None) -> dict[str, list[Receipt]]:
    """Only a recorded link counts: the card, the input the card was made of, or its single event.

    Nothing is attributed by time or by agent. A batch reports just its first event and is left out."""
    inputs = list(inputs)
    by_item = {row.id: row.task_id for row in inputs}
    by_event = {int(row.source_ref): row.task_id for row in inputs
                if row.source_kind == "event" and row.source_ref.isdecimal()}
    task, scope, item = Call.meter["task"].as_string(), Call.meter["room"].as_string(), Call.meter["item"].as_integer()
    direct = [scope == room]
    # Runner receipts without a room are written only for main, the others belong to the Office room.
    if room == "main":
        direct.append(and_(scope.is_(None), Call.workflow == RUN))
    if room == office_room():
        direct.append(and_(scope.is_(None), Call.workflow != RUN))
    links = [and_(task.in_(tuple(ids)), or_(*direct))]
    if by_item:
        links.append(and_(task.is_(None), Call.workflow == "server-dispatcher", item.in_(tuple(by_item))))
    if by_event:
        links.append(and_(task.is_(None), Call.workflow.in_(_ONE_EVENT), Call.event_id.in_(tuple(by_event))))
    query = select(Call.id, Call.receipt_key, Call.created_at, Call.workflow, Call.provider, Call.key_label,
                   Call.tokens_in, Call.tokens_out, Call.latency_ms, Call.success, Call.event_id, Call.meter).where(
        Call.workflow.in_(tuple(OPERATIONS)), Call.created_at <= now, or_(*links))
    if since is not None:
        query = query.where(Call.created_at >= since)
    found: dict[str, list[Receipt]] = defaultdict(list)
    for row in await db.execute(query.order_by(Call.created_at, Call.id)):
        meter = row.meter or {}
        owner = (meter.get("task") or (by_item.get(meter.get("item")) if row.workflow == "server-dispatcher"
                                       else by_event.get(row.event_id)))
        found[owner].append(Receipt(
            row.receipt_key or f"id:{row.id}", row.created_at, row.workflow, row.provider, row.key_label,
            row.tokens_in, row.tokens_out, row.latency_ms, row.success, meter))
    return found


async def read_turns(db: AsyncSession, room: str, ids: Iterable[str], now: datetime,
                     since: datetime) -> dict[str, list[Any]]:
    """Finished model turns of the PM and QA roles for the cards: `agent` and `job_id`. Each one owes a receipt."""
    ids = tuple(ids)
    asked = dict((await db.execute(select(Question.qid, Question.task_id).where(
        Question.room == room, Question.task_id.in_(ids)))).tuples().all())
    payload = Run.data["payload"]
    task, place, qid = payload["task_id"].as_string(), payload["room"].as_string(), payload["qid"].as_integer()
    own = place == room
    if room == office_room():
        own = or_(own, place.is_(None))
    links = [and_(task.in_(ids), own)]
    if asked:
        links.append(and_(task.is_(None), qid.in_(tuple(asked))))
    rows = await db.execute(
        select(Run.agent, Turn.job_id, task.label("task"), qid.label("qid")).join(Turn, Turn.run_id == Run.id)
        .where(Run.agent.in_(ROLES), Run.created_at.between(since, now), Turn.job_id.is_not(None),
               Turn.state.in_(("done", "error")), or_(*links)))
    found: dict[str, list[Any]] = defaultdict(list)
    for row in rows:
        found[row.task or asked[row.qid]].append(row)
    return found
