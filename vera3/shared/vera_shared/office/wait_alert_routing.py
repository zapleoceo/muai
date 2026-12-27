"""Conditions still pending after a watchdog timer freed a manually queued card."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.orm.util import AliasedClass
from sqlalchemy.sql.elements import ColumnElement

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.room.ci_wait import CiCheck
from vera_shared.room.owner_block import OWNER_LABELS, Key, key_parts, of_keys
from vera_shared.room.source_kind import SERVICE


@dataclass(frozen=True)
class BoardWait:
    actor: str
    until: datetime
    reason: str
    ci: CiCheck | None


def _return_marker(event: type[Event] | AliasedClass[Event]) -> ColumnElement[bool]:
    return and_(event.source_kind == SERVICE, or_(
        and_(event.kind == "watchdog_action", event.agent == "watchdog",
             event.data["action"].as_string() == "pm_requeue"),
        and_(event.kind == "lease_expired", event.data["freed"].as_boolean().is_(True))))


def _supersedes_wait(event: type[Event] | AliasedClass[Event]) -> ColumnElement[bool]:
    reassigned = and_(event.kind == "metadata_updated", or_(
        event.data["after"]["responsible"].as_string().is_distinct_from(
            event.data["before"]["responsible"].as_string()),
        event.data["auto_pickup"].as_boolean().is_(True),
        event.data["after"]["auto_pickup"].as_boolean().is_(True)))
    return or_(event.kind.in_(("claimed", "handoff_accept", "offer_accepted", "progress", "unblocked",
                             "resumed", "recovered", "wait_resolved", "start_approved")),
               and_(event.kind == "rebind", event.data["mode"].as_string() == "renewed"), reassigned)


def _carries_wait(event: type[Event] | AliasedClass[Event]) -> ColumnElement[bool]:
    return and_(event.kind == "rebind", event.data["mode"].as_string().in_(("rebind", "takeover")))


def _returned_without_resolution(returned: Event) -> bool:
    data = returned.data or {}
    return returned.kind != "watchdog_action" or (
        data.get("auto_pickup") is False and not data.get("ci") and data.get("from") != "blocked")


def _due(wait: Event, returned: Event) -> datetime | None:
    if wait.fencing_token is None or returned.fencing_token is None or wait.fencing_token > returned.fencing_token:
        return None
    seconds = (wait.data or {}).get("until_seconds")
    if type(seconds) is not int or not 60 <= seconds <= 604800:
        return None
    due = wait.at + timedelta(seconds=seconds)
    return None if returned.kind == "watchdog_action" and due > returned.at else due


def _carried_between(first: int | None, last: int | None, fences: list[int | None]) -> bool:
    if first is None or last is None:
        return False
    return len(fences) == last - first and all(fence == first + i for i, fence in enumerate(fences, 1))


def _same_task(left: type[Event] | AliasedClass[Event], right: type[Event] | AliasedClass[Event]) -> ColumnElement[bool]:
    return and_(left.room == right.room, left.task_id == right.task_id)


async def _returned_waits(db: AsyncSession, keys: list[Key]) -> list[tuple[Event, Event]]:
    returned, wait, earlier, later = (aliased(Event) for _ in range(4))
    latest = (select(func.max(Event.id).label("event_id"))
              .join(Task, and_(Event.room == Task.room, Event.task_id == Task.task_id,
                               Event.fencing_token == Task.fencing_token))
              .where(tuple_(Event.room, Event.task_id).in_(keys), _return_marker(Event))
              .group_by(Event.room, Event.task_id).subquery())
    wait_id = (select(func.max(earlier.id)).where(_same_task(earlier, returned), earlier.kind == "waiting",
                                                earlier.id < returned.id).correlate(returned).scalar_subquery())
    superseded = (select(later.id).where(_same_task(later, wait), later.id > wait.id,
                                         or_(_supersedes_wait(later), later.kind.in_(("waiting", "answered"))))
                  .correlate(wait).exists())
    query = (select(returned, wait).select_from(returned).join(latest, latest.c.event_id == returned.id)
             .join(wait, wait.id == wait_id).where(~superseded))
    return [(row[0], row[1]) for row in await db.execute(query)]


async def _carry_history(db: AsyncSession, pairs: list[tuple[Event, Event]]) -> dict[Key, list[Event]]:
    changed = [(returned, wait) for returned, wait in pairs if returned.fencing_token != wait.fencing_token]
    if not changed:
        return {}
    keys = [(wait.room, wait.task_id) for _, wait in changed]
    result: dict[Key, list[Event]] = {}
    for event in await db.scalars(select(Event).where(
        of_keys(Event.room, Event.task_id, keys), _carries_wait(Event),
        Event.id > min(wait.id for _, wait in changed), Event.id < max(returned.id for returned, _ in changed),
    ).order_by(Event.id)):
        result.setdefault((event.room, event.task_id), []).append(event)
    return result


def _board_ci(value: object) -> CiCheck | None:
    if not isinstance(value, dict):
        return None
    repo, pr, check, head = (value.get(key) for key in ("repo", "pr", "check", "head_sha"))
    if (not isinstance(repo, str) or not re.fullmatch(r"[\w.-]+", repo, re.ASCII)
            or type(pr) is not int or pr <= 0 or not isinstance(check, str) or not check.strip()
            or not isinstance(head, str) or not re.fullmatch(r"[\da-f]{40}", head)):
        return None
    return CiCheck(repo, pr, check, head)


async def board_external_waits(db: AsyncSession, tasks: dict[Key, Task]) -> dict[Key, BoardWait]:
    """Display only: the Telegram compatibility rule for untyped waits does not apply here."""
    found: dict[Key, BoardWait] = {}
    for part in key_parts(tasks):
        pairs = await _returned_waits(db, part)
        history = await _carry_history(db, pairs)
        for returned, wait in pairs:
            key = (wait.room, wait.task_id)
            task = tasks[key]
            if returned.fencing_token != task.fencing_token or not _returned_without_resolution(returned):
                continue
            data = wait.data or {}
            owner = data.get("decision_owner")
            if not isinstance(owner, str) or not owner.strip():
                owner = None
            ci = _board_ci(data.get("ci"))
            if not (owner or ci) or owner in (task.depends_on or ()):
                continue
            if (due := _due(wait, returned)) is None:
                continue
            carried = [e.fencing_token for e in history.get(key, ()) if wait.id < e.id < returned.id]
            if not _carried_between(wait.fencing_token, returned.fencing_token, carried):
                continue
            actor = "owner" if owner in OWNER_LABELS else owner or task.responsible
            if not actor:
                continue
            reason = wait.text or ("Ожидается подтверждение CI" if ci else "Ожидается подтверждение внешнего условия")
            found[key] = BoardWait(actor, due, reason, ci)
    return found


async def expired_external_wait(db: AsyncSession, task: Task, answered: bool) -> tuple[int, str, datetime] | None:
    """A timer freed a deliberately parked card without resolving its recorded condition."""
    if task.auto_pickup or answered or task.waiting_reason is not None or not task.responsible:
        return None
    events = select(Event).where(Event.room == task.room, Event.task_id == task.task_id)
    returned = await db.scalar(events.where(
        Event.fencing_token == task.fencing_token, _return_marker(Event),
    ).order_by(Event.id.desc()).limit(1))
    if not returned or not _returned_without_resolution(returned):
        return None
    wait = await db.scalar(events.where(Event.kind == "waiting", Event.id < returned.id)
                           .order_by(Event.id.desc()).limit(1))
    if not wait or (due := _due(wait, returned)) is None:
        return None
    # Only the lease modes that preserve a wait can account for a changed fence.
    if wait.fencing_token != task.fencing_token:
        carried = list(await db.scalars(events.with_only_columns(Event.fencing_token).where(
            Event.id > wait.id, Event.id < returned.id, _carries_wait(Event),
        ).order_by(Event.id)))
        if not _carried_between(wait.fencing_token, task.fencing_token, carried):
            return None
    # A fresh claim, new work, an explicit resolution or reassignment supersedes the wait.
    if await db.scalar(events.with_only_columns(Event.id).where(
            Event.id > wait.id, _supersedes_wait(Event)).limit(1)):
        return None
    data = wait.data or {}
    owner = data.get("decision_owner")
    if owner and owner in (task.depends_on or ()):
        return None  # _free already confirmed the named dependencies are done
    if not owner and not data.get("ci"):
        # Older callers explicitly opted out of pickup before setting an unstructured wait.
        opt_out = await db.scalar(events.where(
            Event.id < wait.id, Event.fencing_token == wait.fencing_token, Event.agent == wait.agent,
            Event.kind == "metadata_updated", Event.data["auto_pickup"].as_boolean().is_not(None),
        ).order_by(Event.id.desc()).limit(1))
        if not opt_out or opt_out.data.get("auto_pickup") is not False:
            return None
    if not isinstance(owner, str) or not owner or owner in OWNER_LABELS:
        owner = task.responsible
    return wait.id, owner, due
