"""Дельта очереди для живых обновлений: только задачи с событиями после курсора клиента."""
from __future__ import annotations

from datetime import datetime

from vera_shared.db.engine import get_session
from vera_shared.office.janitor.notes import janitor_notes
from vera_shared.timeutil import utc_naive_now

from dashboard.console import live_repo
from dashboard.console.areas import load_rules
from dashboard.console.contracts import QueueChanges
from dashboard.console.live import LOOKBACK
from dashboard.console.queue_view import DONE_DAY, done_day, done_projects, queue_item
from dashboard.tasks_service import load_items, load_recent_done

# Больше событий — клиенту дешевле перечитать очередь целиком (`full`).
MAX_EVENTS = 500


async def queue_changes(since: int, now: datetime | None = None) -> QueueChanges:
    now = now or utc_naive_now()
    # id журнала выдаётся до коммита: окно ниже курсора перечитывается, повтор задачи безвреден
    async with get_session() as s:
        cursor, keys = await live_repo.changed_tasks(s, max(since - LOOKBACK, 0), MAX_EVENTS)
    if keys is None:
        return QueueChanges(generated_at=now, cursor=cursor, full=True)
    rules = load_rules()
    items = await load_items(keys, now)
    notes = await janitor_notes([(i.row.room, i.row.task_id) for i in items], now)
    found = {(i.row.room, i.row.task_id) for i in items}
    projects = done_projects(await load_recent_done(now, now - DONE_DAY), now, rules)
    return QueueChanges(
        generated_at=now, cursor=cursor,
        items=[queue_item(i, now, rules, notes.get((i.row.room, i.row.task_id))) for i in items],
        removed=[[room, task_id] for room, task_id in keys if (room, task_id) not in found],
        done_day=done_day(projects), done_projects=projects)
