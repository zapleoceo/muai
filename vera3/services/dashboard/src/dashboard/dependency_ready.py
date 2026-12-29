"""Wake auto-pickup after the committed completion of a declared dependency."""
from __future__ import annotations

import asyncio
import json
import logging

import asyncpg
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_engine, get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import delivered, pm_owner_choice
from vera_shared.office.intake_common import office_room
from vera_shared.office.janitor.prs import known_repos
from vera_shared.office.janitor.service import pr_refs_of
from vera_shared.office.pm_recovery import recover
from vera_shared.room.answer_requeue import PAUSE_PRIORITY
from vera_shared.room.owner_block import owner_block
from vera_shared.room.personal import is_personal
from vera_shared.room.release_wait import exact_release_report
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_status import BLOCKED, DONE
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

from dashboard.loops import pause

CHANNEL = "office_dependency_done"
log = logging.getLogger(__name__)


async def _parents(room: str, child: str) -> list[str]:
    async with get_session() as db:
        member = Task.depends_on.contains([child])
        if db.get_bind().dialect.name == "sqlite":
            entries = func.json_each(Task.depends_on).table_valued("value")
            member = select(entries.c.value).where(entries.c.value == child).correlate(Task).exists()
        return list(await db.scalars(select(Task.task_id).where(
            Task.room == room, Task.status == BLOCKED, Task.auto_pickup, member,
            Task.task_id != child,
        ).order_by(Task.task_id)))


async def _release_needs_coordination(db: AsyncSession, row: Task) -> bool:
    # A link alone proves nothing. Leave ambiguous submissions to the normal release path.
    if await delivered.delivery(db, row):
        return False
    if exact_release_report(row) or pr_refs_of(row, known_repos()):
        return True
    data = Event.data
    return bool(await db.scalar(select(Event.id).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.kind == "watchdog_action",
        data["action"].as_string() == "pr_release_wait",
        data["merge_sha"].as_string().is_not(None), data["deploy_run"].as_string().is_not(None),
    ).limit(1)))


async def _recheck(room: str, parent: str, child: str) -> bool:
    async with get_session() as db:
        row = await db.get(Task, (room, parent), with_for_update={"skip_locked": True})
        if (not row or row.status != BLOCKED or child not in (row.depends_on or ())
                or not row.auto_pickup or row.pending_handoff_to or row.priority >= PAUSE_PRIORITY
                or is_personal(row)):
            return False
        now = utc_naive_now()
        if row.lease_holder and (row.lease_until is None or row.lease_until > now):
            return False
        if (await owner_block(db, row)).active or await pm_owner_choice.owner_assigned(db, row):
            return False
        if await attestation_for(db, room, parent) or await _release_needs_coordination(db, row):
            return False
        label = (await attention_map(db, [row], now))[room, parent]
        # The recovery gate rechecks all dependency statuses under this parent lock,
        # including the child from the notification, and writes the ordinary wake event.
        return bool(await recover(db, row, label, now))


async def recheck_parents(room: str, child: str) -> list[str]:
    if room != office_room():
        return []
    async with get_session() as db:
        if await db.scalar(select(Task.status).where(Task.room == room, Task.task_id == child)) != DONE:
            return []
    ready = []
    for parent in await _parents(room, child):
        try:
            if await _recheck(room, parent, child):
                ready.append(parent)
        except Exception as exc:  # noqa: BLE001 - the watchdog can retry this parent independently
            log.warning("Dependency recovery deferred: %s", type(exc).__name__)
    return ready


async def _listen() -> None:
    url = get_engine().url.set(drivername="postgresql")
    conn = await asyncpg.connect(url.render_as_string(hide_password=False), timeout=4)
    wake = asyncio.Event()
    pending: dict[tuple[str, str], None] = {}

    def notified(_conn: asyncpg.Connection, _pid: int, _channel: str, payload: str) -> None:
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            return
        if (len(pending) < 128 and isinstance(event, list) and len(event) == 2
                and all(isinstance(item, str) for item in event) and event[0] == office_room()):
            pending[(event[0], event[1])] = None
            wake.set()

    try:
        conn.add_termination_listener(lambda _: wake.set())
        await conn.add_listener(CHANNEL, notified)
        while not conn.is_closed():
            await pause(60, wake)
            wake.clear()
            for room, child in tuple(pending):
                del pending[(room, child)]
                await recheck_parents(room, child)
    finally:
        conn.terminate()


async def loop() -> None:
    if get_engine().dialect.name != "postgresql":
        return
    while True:
        try:
            await _listen()
        except Exception as exc:  # noqa: BLE001 - reconnect after a failed listener or scan
            log.warning("Dependency listener unavailable: %s", type(exc).__name__)
        await pause(2)
