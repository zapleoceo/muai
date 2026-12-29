"""Measure available development time, excluding intervals waiting for the owner."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime

from sqlalchemy import func, select
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.office.sla_repo import CAPTURE_KINDS
from vera_shared.room.owner_block import OWNER_LABELS, parse_snooze

from dashboard.console.contracts import StageSla

TARGET_S = 60
_CODE = re.compile(r"(?:^|/)(?:src|tests?|migrations|\.github/workflows)/|"
                   r"\.(?:py|js|ts|tsx|jsx|go|rs|java|kt|php|css|sql|cpp|cs|swift|vue|dart|rb)$", re.I)
_REPO = re.compile(r"https://(?:github\.com/[^/]+/[^/]+/(?:pull/\d+|tree/[^/]+|blob/.+)"
                   r"|gitlab\.com/.+/-/(?:merge_requests/\d+|tree/[^/]+|blob/.+))(?:[/?#].*)?$", re.I)
_COORDINATOR = re.compile(r"(?:^|[_-])(?:dispatcher|pm|otk|qa|watchdog)(?:$|[_-])", re.I)
_EVENTS = (*CAPTURE_KINDS, "qa_required", "paused", "resumed", "waiting", "wait_resolved",
           "question", "question_closed", "answered", "ack_answer", "watchdog_action")


def development(task, events, brief) -> bool:
    if brief or any(e.kind == "qa_required" and (e.data or {}).get("role") == "developer" for e in events):
        return True
    if any(_CODE.search(str(path).replace("\\", "/")) for path in task.paths or ()):
        return True
    return any(isinstance(ref, dict) and ref.get("kind") == "url" and _REPO.fullmatch(str(ref.get("ref")))
               for ref in task.refs or ())


def _developer(event, target: str | None) -> bool:
    if event.kind not in CAPTURE_KINDS or not event.agent or event.agent in {"vera", "owner", "office_dashboard"}:
        return False
    if _COORDINATOR.search(event.agent):
        return False
    role = (event.data or {}).get("role")
    if role:
        return role == "developer"
    # Legacy captures lack a role. A session label identifies an assignee, never a role.
    return (bool(target and (event.session or event.agent) == target)
            or event.agent in {"dot", "codex", "claude", "claude-cloud", "claude-duet"})


def _holds(events, start: datetime, end: datetime) -> float:
    """Merge owner holds, clipping intervals to readiness and acceptance."""
    held = {}
    intervals = []
    for event in events:
        if event.at > end:
            break
        data, kind = event.data or {}, event.kind
        key = None
        if kind in ("paused", "resumed") and data.get("by") == "owner":
            key = "pause"
        elif kind == "wait_resolved" or (kind == "waiting" and data.get("decision_owner") in OWNER_LABELS):
            key = "wait"
        elif kind in ("question", "answered", "question_closed", "ack_answer"):
            key = ("question", data.get("qid"))
        elif kind == "watchdog_action" and data.get("action") == "owner_snooze":
            until = parse_snooze(data)
            if until:
                intervals.append((event.at, min(end, until)))
        if key is not None:
            if kind in ("paused", "waiting", "question"):
                held.setdefault(key, event.at)
            elif key in held:
                intervals.append((held.pop(key), event.at))
    intervals.extend((a, end) for a in held.values())
    seconds = 0.0
    cursor = start
    for left, right in sorted(intervals):
        seconds += max(0, (right - max(left, cursor)).total_seconds())
        cursor = max(cursor, right)
    return seconds


def measure(tasks, by_task, dependencies, briefs, now: datetime) -> StageSla:
    within = total = overdue = closed_unconfirmed = 0
    for task in tasks:
        events = by_task.get(task.task_id, [])
        brief = briefs.get(task.task_id)
        if not development(task, events, brief):
            continue
        resolved = [dependencies.get(key) for key in (task.depends_on or [])]
        if any(at is None for at in resolved):
            continue
        ready = max([task.created_at, *resolved])
        accepted = next((e.at for e in events if e.at >= ready and _developer(e, brief)), None)
        if accepted is None and task.status == "done":
            # Closing a task does not certify when a developer took it.
            closed_unconfirmed += 1
            total += 1
            continue
        end = accepted or now
        if end < ready:
            continue
        elapsed = (end - ready).total_seconds() - _holds(events, ready, end)
        if accepted is None:
            if elapsed <= TARGET_S:
                continue
            overdue += 1
        elif elapsed <= TARGET_S:
            within += 1
        total += 1
    return stage(TARGET_S, total, within, overdue, closed_unconfirmed)


def stage(target: int, total: int, within: int, pending: int, closed_unconfirmed: int = 0) -> StageSla:
    return StageSla(target_s=target, total=total, within=within, pending_late=pending,
                    closed_unconfirmed=closed_unconfirmed,
                    share_pct=round(100 * within / total, 1) if total else None)


async def report(db, since: datetime, now: datetime) -> StageSla:
    room = office_room()
    tasks = (await db.execute(select(Task.task_id, Task.status, Task.created_at, Task.paths, Task.refs, Task.depends_on)
             .where(Task.room == room, Task.created_at.between(since, now), Task.status != "cancelled",
                    func.lower(func.coalesce(Task.project, "")) != "sandbox"))).all()
    if not tasks:
        return stage(TARGET_S, 0, 0, 0)
    keys = [task.task_id for task in tasks]
    events = defaultdict(list)
    for row in await db.execute(select(Event.task_id, Event.kind, Event.at, Event.agent, Event.session, Event.data)
                                .where(Event.room == room, Event.task_id.in_(keys), Event.kind.in_(_EVENTS),
                                       Event.at <= now).order_by(Event.at, Event.id)):
        events[row.task_id].append(row)
    deps = {dep for task in tasks for dep in task.depends_on or []}
    dependencies = dict((await db.execute(select(Task.task_id, Task.updated_at)
                         .where(Task.room == room, Task.task_id.in_(deps), Task.status == "done"))).all()) if deps else {}
    if dependencies:
        # Editing a completed dependency must not move the readiness timestamp.
        dependencies.update((await db.execute(
            select(Event.task_id, func.max(Event.at))
            .where(Event.room == room, Event.task_id.in_(dependencies.keys()), Event.kind == "done")
            .group_by(Event.task_id))).all())
    briefs = dict((await db.execute(select(Item.id, Item.body["responsible"].as_string())
                  .where(Item.kind == "office_pm", Item.id.in_(keys), Item.body["state"].as_string() == "ready"))).all())
    return measure(tasks, events, dependencies, briefs, now)
