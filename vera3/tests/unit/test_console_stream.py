"""Поток живых обновлений пульта: SSE по журналу задач, курсор, догон, пульс, сессия, видимость."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import aclosing

import pytest
from console_kit import client, console_app
from dashboard.console import live, routes, session
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.room import questions, tasks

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


async def frames(after: int | None, count: int, **timing: float) -> list[str]:
    out: list[str] = []
    async with aclosing(live.change_stream(after, never, always, poll_s=0, **timing)) as stream:
        async for frame in stream:
            out.append(frame)
            if len(out) == count:
                break
    return out


async def claim(task_id: str) -> int:
    held = await tasks.claim(room="main", task_id=task_id, agent="claude", lease_seconds=900,
                             title="секретный заголовок token=abcdef123456")
    return held["fencing_token"]


async def test_stream_is_owner_only(sqlite_db):
    async with client(console_app(), signed_in=False) as c:
        response = await c.get("/console/api/stream")
    assert response.status_code == 401


async def test_hello_then_change_after_a_task_changes(sqlite_db):
    token = await claim("T-1")
    async with aclosing(live.change_stream(None, never, always, poll_s=0)) as stream:
        hello = await stream.__anext__()
        assert hello.startswith(f"retry: {live.RETRY_MS}\n")
        kind, start, data = parse(hello)
        assert kind == "hello" and data == {"cursor": start} and start > 0
        await questions.ask(room="main", task_id="T-1", agent="claude",
                            fencing_token=token, question="Какой домен?")
        kind, cursor, data = parse(await stream.__anext__())
    assert kind == "change" and cursor > start and data == {"cursor": cursor}


async def test_frames_carry_neither_text_nor_addresses(sqlite_db):
    await claim("T-1")
    stream = "".join(await frames(0, 2))
    for leak in ("abcdef123456", "секретный", "T-1", "main", "task"):
        assert leak not in stream


async def test_resume_sends_what_was_missed_since_last_event_id(sqlite_db):
    await claim("T-1")
    _, seen, _ = parse((await frames(None, 1))[0])
    await claim("T-2")
    await claim("T-3")
    hello, change = await frames(seen, 2)
    assert parse(hello)[1] == seen
    kind, cursor, data = parse(change)
    assert kind == "change" and cursor > seen and data == {"cursor": cursor}


async def test_too_far_behind_gets_resync(sqlite_db, monkeypatch):
    monkeypatch.setattr(live, "RESYNC_AFTER", 2)
    for n in range(4):
        await claim(f"T-{n}")
    hello, resync = await frames(1, 2)
    kind, cursor, data = parse(resync)
    assert kind == "resync" and data == {"cursor": cursor} and cursor > 1


async def test_cursor_from_another_database_starts_from_the_top(sqlite_db):
    await claim("T-1")
    kind, cursor, _ = parse((await frames(10**9, 1))[0])
    assert kind == "hello" and cursor < 10**9


async def test_heartbeat_when_nothing_changes(sqlite_db):
    hello, ping = await frames(None, 2, heartbeat_s=0)
    assert ping == ": ping\n\n"


async def test_disconnect_stops_the_stream_and_frees_the_slot(sqlite_db):
    calls = 0

    async def gone() -> bool:
        nonlocal calls
        calls += 1
        return calls > 1

    out = [frame async for frame in live.change_stream(None, gone, always, poll_s=0)]
    assert len(out) == 1 and calls == 2
    assert live._open_streams == 0 and live.stream_slot_free()


async def test_route_resumes_from_last_event_id_with_unbuffered_headers(sqlite_db, monkeypatch):
    await claim("T-1")
    real = live.change_stream

    async def two(after: int | None, gone, allowed) -> AsyncIterator[str]:
        async with aclosing(real(after, gone, allowed, poll_s=0)) as stream:
            yield await stream.__anext__()
            yield await stream.__anext__()

    monkeypatch.setattr(routes.live, "change_stream", two)
    async with client(console_app()) as c:
        response = await c.get("/console/api/stream", headers={"Last-Event-ID": "1"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    hello, change = response.text.split("\n\n")[:2]
    assert parse(hello)[1] == 1 and parse(change)[0] == "change"


async def test_an_expired_session_closes_the_open_stream(sqlite_db):
    token = await claim("T-1")
    left = [True]
    out: list[str] = []
    async def allowed() -> bool:
        return left[0]

    async for frame in live.change_stream(None, never, allowed, poll_s=0):
        out.append(frame)
        left[0] = False
        await questions.ask(room="main", task_id="T-1", agent="claude",
                            fencing_token=token, question="после протухания")
    assert len(out) == 1 and parse(out[0])[0] == "hello"
    assert live._open_streams == 0


async def test_the_route_rechecks_the_session_on_every_cycle(sqlite_db, monkeypatch):
    await claim("T-1")
    real = session.active_session
    checks = {"n": 0}

    async def expiring(token):
        checks["n"] += 1
        return await real(token) if checks["n"] <= 2 else None

    monkeypatch.setattr(live, "POLL_S", 0)
    monkeypatch.setattr(session, "active_session", expiring)
    async with client(console_app()) as c:
        response = await c.get("/console/api/stream")
    frames_out = [f for f in response.text.split("\n\n") if f.strip()]
    assert response.status_code == 200 and checks["n"] >= 3
    assert all(parse(f)[0] in ("hello", None) for f in frames_out)


async def test_the_stream_has_a_lifetime_limit(sqlite_db):
    out = [frame async for frame in live.change_stream(None, never, always, poll_s=0, max_s=0)]
    assert len(out) == 1 and parse(out[0])[0] == "hello"


async def test_events_outside_the_queue_are_invisible(sqlite_db):
    await claim("T-1")
    async with get_session() as s:
        s.add(RoomTaskEventRow(room="other", task_id="ghost", kind="progress", agent="claude"))
        await s.commit()
    hello, ping = await frames(None, 2, heartbeat_s=0)
    async with get_session() as s:
        ghost = max((await s.execute(select(RoomTaskEventRow.id))).scalars().all())
    assert parse(hello)[1] < ghost and ping == ": ping\n\n"


async def test_too_many_streams_get_503(sqlite_db, monkeypatch):
    monkeypatch.setattr(live, "MAX_STREAMS", 0)
    async with client(console_app()) as c:
        response = await c.get("/console/api/stream")
    assert response.status_code == 503 and response.headers["retry-after"] == "30"


@pytest.mark.parametrize(("raw", "expected"), [
    (None, None), ("", None), ("abc", None), ("-1", None), ("9" * 19, None), (" 42 ", 42),
])
async def test_parse_cursor(raw, expected):
    assert live.parse_cursor(raw) == expected


async def beat(task_id: str, token: int, **fields) -> None:
    await tasks.update(room="main", task_id=task_id, agent="claude", fencing_token=token,
                       extend_seconds=900, **fields)


async def test_heartbeat_only_events_emit_no_change_but_advance_the_cursor(sqlite_db):
    token = await claim("T-1")
    async with get_session() as s:
        base = (await s.execute(select(RoomTaskEventRow.id).order_by(
            RoomTaskEventRow.id.desc()).limit(1))).scalar_one()
    cursor = live._Cursor(base)
    await beat("T-1", token)
    await beat("T-1", token)
    cursor, frame = await live._tick(cursor)
    assert frame is None and cursor.at == base + 2
    cursor, frame = await live._tick(cursor)
    assert frame is None and cursor.at == base + 2


async def test_progress_and_metadata_heartbeat_still_emit_change(sqlite_db):
    token = await claim("T-1")
    async with get_session() as s:
        base = (await s.execute(select(RoomTaskEventRow.id).order_by(
            RoomTaskEventRow.id.desc()).limit(1))).scalar_one()
    cursor = live._Cursor(base)
    await beat("T-1", token)
    await beat("T-1", token, priority=0)
    cursor, frame = await live._tick(cursor)
    assert parse(frame)[0] == "change" and cursor.at == base + 2
    await beat("T-1", token)
    cursor, frame = await live._tick(cursor)
    assert frame is None and cursor.at == base + 3
    await tasks.update(room="main", task_id="T-1", agent="claude", fencing_token=token,
                       note="сделал шаг")
    cursor, frame = await live._tick(cursor)
    assert parse(frame)[0] == "change" and cursor.at == base + 4
