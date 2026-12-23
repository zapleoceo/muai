"""Продления аренды в живом потоке: без change, курсор кадром `lease`, догон после переподключения."""
from __future__ import annotations

import json
from contextlib import aclosing
from datetime import timedelta

import pytest
from dashboard.console import live
from dashboard.console.queue_view import queue_view
from sqlalchemy import func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import tasks
from vera_shared.room.task_events import record_event

pytestmark = pytest.mark.asyncio


async def never() -> bool:
    return False


async def always() -> bool:
    return True


def parse(frame: str) -> tuple[str | None, int | None, dict | None]:
    kind = cursor = data = None
    for line in frame.strip().splitlines():
        key, _, value = line.partition(": ")
        if key == "event":
            kind = value
        elif key == "id":
            cursor = int(value)
        elif key == "data":
            data = json.loads(value)
    return kind, cursor, data


async def claim(task_id: str, lease_seconds: int = 900) -> int:
    held = await tasks.claim(room="main", task_id=task_id, agent="claude",
                             lease_seconds=lease_seconds, title="задача")
    return held["fencing_token"]


async def beat(task_id: str, token: int, **fields) -> None:
    """A renewal as the journal kept it before migration 123. A field edit is a real update."""
    if fields:
        await tasks.update(room="main", task_id=task_id, agent="claude",
                           fencing_token=token, extend_seconds=900, **fields)
        return
    async with get_session() as s:
        await record_event(s, room="main", task_id=task_id, kind="heartbeat",
                           agent="claude", fencing_token=token)


async def progress(task_id: str, token: int) -> None:
    await tasks.update(room="main", task_id=task_id, agent="claude", fencing_token=token,
                       note="сделал шаг")


async def top() -> int:
    async with get_session() as s:
        return int((await s.execute(select(func.max(RoomTaskEventRow.id)))).scalar_one())


async def test_heartbeat_only_events_emit_no_change_but_advance_the_cursor(sqlite_db):
    token = await claim("T-1")
    base = await top()
    cursor = await live._known(base)
    await beat("T-1", token)
    await beat("T-1", token)
    cursor, frame = await live._tick(cursor)
    assert frame is None and cursor.at == base + 2
    cursor, frame = await live._tick(cursor)
    assert frame is None and cursor.at == base + 2


async def test_metadata_heartbeat_and_progress_after_heartbeats_emit_change(sqlite_db):
    token = await claim("T-1")
    base = await top()
    cursor = await live._known(base)
    await beat("T-1", token)
    await beat("T-1", token, priority=0)
    cursor, frame = await live._tick(cursor)
    assert parse(frame)[0] == "change" and cursor.at == base + 2
    for _ in range(3):
        await beat("T-1", token)
    await progress("T-1", token)
    cursor, frame = await live._tick(cursor)
    assert parse(frame) == ("change", base + 6, {"topic": "tasks", "cursor": base + 6})


async def test_lease_frame_carries_only_the_cursor_and_is_not_repeated(sqlite_db):
    token = await claim("T-1")
    async with aclosing(live.change_stream(None, never, always, poll_s=0, heartbeat_s=0)) as stream:
        start = parse(await stream.__anext__())[1]
        for _ in range(3):
            await beat("T-1", token)
        assert parse(await stream.__anext__()) == ("lease", start + 3, {"cursor": start + 3})
        assert await stream.__anext__() == ": ping\n\n"
        await progress("T-1", token)
        assert parse(await stream.__anext__()) == ("change", start + 4, {"topic": "tasks", "cursor": start + 4})


async def test_reconnect_after_heartbeats_resumes_without_replay_or_loss(sqlite_db, monkeypatch):
    monkeypatch.setattr(live, "RESYNC_AFTER", 8)
    token = await claim("T-1")
    async with aclosing(live.change_stream(None, never, always, poll_s=0, heartbeat_s=0)) as stream:
        start = parse(await stream.__anext__())[1]
        for _ in range(8):
            await beat("T-1", token)
        kind, leased, _ = parse(await stream.__anext__())
    assert kind == "lease"
    # обрыв: ещё серия продлений, затем настоящий шаг соседней задачи
    for _ in range(4):
        await beat("T-1", token)
    other = await claim("T-2")
    await progress("T-2", other)
    async with aclosing(live.change_stream(leased, never, always, poll_s=0, heartbeat_s=0)) as stream:
        hello = parse(await stream.__anext__())
        change = parse(await stream.__anext__())
        after = await stream.__anext__()
    assert hello[:2] == ("hello", leased)
    assert change == ("change", await top(), {"topic": "tasks", "cursor": await top()})
    assert after == ": ping\n\n"
    # без кадра `lease` браузер вернулся бы со стартовым курсором и получил бы resync
    async with aclosing(live.change_stream(start, never, always, poll_s=0)) as stream:
        await stream.__anext__()
        assert parse(await stream.__anext__())[0] == "resync"


async def test_renewed_lease_without_field_changes_is_not_shown_as_lost(sqlite_db):
    token = await claim("T-1", lease_seconds=60)
    base = await top()
    await tasks.update(room="main", task_id="T-1", agent="claude", fencing_token=token,
                       extend_seconds=900)
    assert await top() == base
    async with get_session() as s:
        row = (await s.execute(select(RoomTaskRow).where(RoomTaskRow.task_id == "T-1"))).scalar_one()
    # экран читает срок из базы в момент чтения: после исходных 60 с задача всё ещё в работе
    later = row.lease_until - timedelta(seconds=30)
    view = await queue_view("active", now=later)
    item = next(i for i in view.items if i.task_id == "T-1")
    assert item.state == "in_progress" and item.holder is not None
    expired = await queue_view("active", now=row.lease_until + timedelta(seconds=1))
    assert next(i for i in expired.items if i.task_id == "T-1").state == "lease_expired"
