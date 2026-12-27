"""Search results use the same card representation as the owner's board."""
from __future__ import annotations

import base64
import json

from vera_shared.db.engine import get_session
from vera_shared.office.janitor.notes import janitor_notes
from vera_shared.timeutil import utc_naive_now

from dashboard.console.areas import load_rules
from dashboard.console.contracts import CompletedQueue
from dashboard.console.executor_passports import with_passports
from dashboard.console.queue_view import COMPLETED_PAGE_SIZE, _parse_before, queue_item
from dashboard.console.task_estimate import with_forecasts
from dashboard.console.waits import board_waits
from dashboard.queue_search_repo import search_page
from dashboard.tasks_service import load_items


def _validate_text(value: str) -> None:
    if "\x00" in value:
        raise ValueError("NUL character in task search")
    value.encode("utf-8")


async def search_view(query: str, before: str | None) -> CompletedQueue:
    _validate_text(query)
    cursor = _parse_before(before) if before is not None else None
    if cursor is not None:
        _validate_text(cursor[1])
        _validate_text(cursor[2])
    terms = tuple(dict.fromkeys(query.split()))
    if not terms:
        return CompletedQueue(items=[], total=0)
    async with get_session() as session:
        total, page = await search_page(session, terms, cursor, COMPLETED_PAGE_SIZE)
    visible = page[:COMPLETED_PAGE_SIZE]
    if not visible:
        return CompletedQueue(items=[], total=total)

    now = utc_naive_now()
    keys = [(room, task_id) for _, room, task_id in visible]
    by_key = {(item.row.room, item.row.task_id): item for item in await load_items(keys, now)}
    items = [by_key[key] for key in keys if key in by_key]
    rules = load_rules()
    notes = await janitor_notes(keys, now)
    waits = await board_waits(items, now, rules)
    cards = await with_passports([
        queue_item(item, now, rules, notes.get((item.row.room, item.row.task_id)), waits)
        for item in items
    ], items)
    cards = await with_forecasts(cards, [item.row for item in items], now)

    following = None
    if len(page) > COMPLETED_PAGE_SIZE:
        at, room, task_id = visible[-1]
        value = json.dumps([at.isoformat(), room, task_id], ensure_ascii=False)
        following = base64.urlsafe_b64encode(value.encode()).decode()
    return CompletedQueue(items=cards, total=total, next=following)
