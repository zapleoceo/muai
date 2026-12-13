"""Поток живых обновлений пульта: SSE по журналу задач, курсор, догон, пульс, отключение."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import aclosing

import pytest
from console_kit import client, console_app
from dashboard.console import live, routes
from vera_shared.room import questions, tasks

pytestmark = pytest.mark.asyncio


async def never() -> bool:
    return False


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
    async with aclosing(live.change_stream(after, never, poll_s=0, **timing)) as stream:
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
    async with aclosing(live.change_stream(None, never, poll_s=0)) as stream:
        hello = await stream.__anext__()
        assert hello.startswith(f"retry: {live.RETRY_MS}\n")
        kind, start, data = parse(hello)
        assert kind == "hello" and data == {"cursor": start} and start > 0
        await questions.ask(room="main", task_id="T-1", agent="claude",
                            fencing_token=token, question="Какой домен?")
        kind, cursor, data = parse(await stream.__anext__())
    assert kind == "change" and cursor > start and data["cursor"] == cursor
    assert data["tasks"] == [{"room": "main", "task_id": "T-1"}]


async def test_payload_has_no_task_text(sqlite_db):
    await claim("T-1")
    stream = await frames(0, 2)
    assert "abcdef123456" not in "".join(stream) and "секретный" not in "".join(stream)


async def test_resume_sends_what_was_missed_since_last_event_id(sqlite_db):
    await claim("T-1")
    _, seen, _ = parse((await frames(None, 1))[0])
    await claim("T-2")
    await claim("T-3")
    hello, change = await frames(seen, 2)
    assert parse(hello)[1] == seen
    kind, cursor, data = parse(change)
    assert kind == "change" and cursor > seen
    assert [t["task_id"] for t in data["tasks"]] == ["T-2", "T-3"]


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

    out = [frame async for frame in live.change_stream(None, gone, poll_s=0)]
    assert len(out) == 1 and calls == 2
    assert live._open_streams == 0 and live.stream_slot_free()


async def test_route_resumes_from_last_event_id_with_unbuffered_headers(sqlite_db, monkeypatch):
    await claim("T-1")
    real = live.change_stream

    async def two(after: int | None, gone) -> AsyncIterator[str]:
        async with aclosing(real(after, gone, poll_s=0)) as stream:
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
