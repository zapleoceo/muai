"""Дельта очереди для живых обновлений: только задачи с событиями после курсора клиента."""
from __future__ import annotations

from asyncio import gather
from datetime import datetime

from vera_shared.db.engine import get_session
from vera_shared.office.janitor.notes import janitor_notes
from vera_shared.timeutil import utc_naive_now

from dashboard import tasks_repo
from dashboard.console import live_repo
from dashboard.console.areas import load_rules
from dashboard.console.contracts import QueueChanges
from dashboard.console.executor_passports import with_passports
from dashboard.console.live import LOOKBACK
from dashboard.console.queue_view import DONE_DAY, done_day, project_counts, queue_item
from dashboard.console.task_estimate import with_forecasts
from dashboard.console.waits import board_waits
from dashboard.poll_read import PollRead
from dashboard.tasks_service import classify, load_items, pending_deliveries

# Больше событий — клиенту дешевле перечитать очередь целиком (`full`).
MAX_EVENTS = 500
_changes = PollRead[QueueChanges]()


async def queue_changes(since: int, now: datetime | None = None, *, active_only: bool = False) -> QueueChanges:
    if now is not None:
        return await _build_changes(since, now, active_only=active_only)
    return await _changes.get(
        lambda: _build_changes(since, utc_naive_now(), active_only=active_only),
        key=(since, active_only),
    )


async def _build_changes(since: int, now: datetime, *, active_only: bool) -> QueueChanges:
    # id журнала выдаётся до коммита: окно ниже курсора перечитывается, повтор задачи безвреден
    async with get_session() as s:
        cursor, keys = await live_repo.changed_tasks(s, max(since - LOOKBACK, 0), MAX_EVENTS, now)
    if keys is None:
        return QueueChanges(generated_at=now, cursor=cursor, full=True)
    rules = load_rules()
    items = await load_items(keys, now)
    if active_only:
        items = [item for item in items if classify(item.attention) != "done"]
    notes, waits = await gather(janitor_notes([(i.row.room, i.row.task_id) for i in items], now), board_waits(items, now, rules))
    found = {(i.row.room, i.row.task_id) for i in items}
    async with get_session() as s:
        recent = await tasks_repo.recent_done_fields(s, now - DONE_DAY)
        pending = await pending_deliveries(s, recent, now)
        total = max(0, await tasks_repo.count_completed(s) - len(pending)) if active_only else None
    # A concurrent close after now still affects the archive total and delivery, not the day window.
    projects = project_counts((r for r in recent if r.updated_at <= now and (r.room, r.task_id) not in pending), rules)
    shown = await with_passports([queue_item(i, now, rules, notes.get((i.row.room, i.row.task_id)), waits)
                                  for i in items], items)
    return QueueChanges(
        generated_at=now, cursor=cursor,
        items=await with_forecasts(shown, [item.row for item in items], now),
        removed=[[room, task_id] for room, task_id in keys if (room, task_id) not in found],
        done_day=done_day(projects), done_projects=projects,
        completed_count=total)
