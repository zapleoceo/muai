"""Поиск зависших задач для пульта владельца: чтение таблиц комнаты, решение — в `stall_rules`."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.owner_block import (
    Key,
    folded_pauses,
    last_events,
    owner_block_of,
    pause_slots,
    snooze_event,
    snooze_of,
    unresolved_keys,
)
from vera_shared.room.stall_rules import ACTIVE_STATUSES, StallFacts, is_stalled
from vera_shared.room.stall_scope import excluded_projects, off_board
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_event

SNOOZE, ATTESTED = "snooze", "attested"


@dataclass(frozen=True)
class Stalled:
    room: str
    task_id: str
    title: str | None
    project: str | None
    status: str
    note: str | None
    next_action: str | None
    idle: timedelta


def last_activity(row: RoomTaskRow) -> datetime:
    marks = [t for t in (row.updated_at, row.last_progress_at, row.created_at) if t is not None]
    return max(marks)


def stall_slots() -> dict[str, Any]:
    """Условия `last_events` для пульта: паузы, отсрочка владельца и аттестация."""
    return {**pause_slots(), SNOOZE: snooze_event(), ATTESTED: attestation_event()}


async def facts_map(s: AsyncSession, rows: Sequence[RoomTaskRow],
                    now: datetime) -> dict[Key, StallFacts]:
    """Факты для набора карточек: два запроса на часть `key_parts`, а не по запросу на карточку."""
    keys = [(r.room, r.task_id) for r in rows]
    questioned = await unresolved_keys(s, keys)
    last = await last_events(s, keys, stall_slots())
    found: dict[Key, StallFacts] = {}
    for row in rows:
        key = (row.room, row.task_id)
        marks = last.get(key, {})
        found[key] = StallFacts(
            status=row.status,
            live_lease=bool(row.lease_holder and row.lease_until and row.lease_until > now),
            owner_blocked=owner_block_of(row, questioned=key in questioned,
                                         pauses=folded_pauses(marks)).active,
            recovery_hold=bool(row.recovery_hold),
            attested=ATTESTED in marks,
            waiting_until=row.waiting_until,
            last_activity=last_activity(row),
            snooze_until=snooze_of(marks.get(SNOOZE)))
    return found


async def facts_of(s: AsyncSession, row: RoomTaskRow, now: datetime) -> StallFacts:
    """Факты одной карточки — то же групповое чтение `facts_map` из одной карточки."""
    return (await facts_map(s, [row], now))[(row.room, row.task_id)]


def _view(row: RoomTaskRow, now: datetime) -> Stalled:
    return Stalled(room=row.room, task_id=row.task_id, title=row.title, project=row.project,
                   status=row.status, note=row.note, next_action=row.next_action,
                   idle=now - last_activity(row))


async def stalled_tasks(now: datetime | None = None) -> list[Stalled]:
    """Зависшие задачи, самые давние первыми; задачи из Jira (`stall_scope`) не берутся."""
    now = now or utc_naive_now()
    projects = excluded_projects()
    async with get_session() as s:
        rows = (await s.execute(select(RoomTaskRow).where(
            RoomTaskRow.status.in_(ACTIVE_STATUSES)))).scalars().all()
        mine = [r for r in rows if not off_board(r.task_id, r.project, r.refs, projects)]
        facts = await facts_map(s, mine, now)
        found = [_view(row, now) for row in mine
                 if is_stalled(facts[(row.room, row.task_id)], now)]
    return sorted(found, key=lambda t: (-t.idle, t.room, t.task_id))
