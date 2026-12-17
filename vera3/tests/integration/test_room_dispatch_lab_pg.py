"""No remote clients. The same scenario runs in CI or against throwaway PostgreSQL."""

from __future__ import annotations

import asyncio
import os
from contextlib import suppress
from datetime import timedelta
from time import monotonic

import asyncpg
from vera_shared.db.engine import close_engine, get_engine, init_engine
from vera_shared.office.dispatch.lab.engine import checkpoint, decide_one, drain
from vera_shared.office.dispatch.lab.schema import (
    ROOM,
    SERVICE,
    install_fixture,
    require_fixture,
)
from vera_shared.office.dispatch.lab.service import serve
from vera_shared.room.messages import NOTIFY_CHANNEL, post_message
from vera_shared.room.task_lifecycle import claim
from vera_shared.room.task_open import open_task
from vera_shared.timeutil import utc_naive_now


async def _new(tid, project="Fixture", **kwargs):
    return await open_task(
        room=ROOM,
        task_id=tid,
        title=None,
        paths=None,
        agent="fixture_sender",
        project=project,
        auto_pickup=False,
        **kwargs,
    )


async def _message(mid, body="work", session="fixture_project_Fixture", **kwargs):
    return await post_message(
        room=ROOM,
        message_id=mid,
        from_agent="fixture_sender",
        from_session=session,
        to_agent="fixture_pm",
        body=body,
        **kwargs,
    )


async def _cursor(conn, source):
    return await conn.fetchval("SELECT through FROM dispatch_lab_positions WHERE source=$1", source)


async def _assignment(conn, tid):
    return tuple(
        await conn.fetchrow(
            """
        SELECT responsible, next_checkpoint_at IS NOT NULL,
          (SELECT count(*) FROM room_messages m WHERE m.room=t.room AND m.task_id=t.task_id
              AND from_agent=$3 AND message_id LIKE 'lab-wake-%'),
          (SELECT count(*) FROM room_task_events e WHERE e.room=t.room AND e.task_id=t.task_id
              AND e.kind='metadata_updated' AND e.agent=$3)
        FROM room_tasks t WHERE t.room=$1 AND t.task_id=$2
    """,
            ROOM,
            tid,
            SERVICE,
        )
    )


async def _fence(conn):
    event = asyncio.Event()

    def callback(*_):
        event.set()

    await conn.add_listener("lab_fence", callback)
    await conn.execute("NOTIFY lab_fence")
    await asyncio.wait_for(event.wait(), 3)
    await conn.remove_listener("lab_fence", callback)


async def _first(conn):
    assert (await _message("m1"))[1] is False
    await conn.execute("SELECT nextval(pg_get_serial_sequence('room_messages','id'))")
    assert not (await _message("m2", "same work", in_reply_to="m1"))[1]
    await drain()
    assert (
        await conn.fetchval("SELECT count(*) FROM dispatch_lab_decisions WHERE outcome='pending'")
        == 2
    )
    assert not await conn.fetchval("SELECT count(*) FROM room_tasks WHERE room=$1", ROOM)
    assert await _cursor(conn, "message") == await conn.fetchval(
        "SELECT id FROM room_messages WHERE room=$1 AND message_id='m2'", ROOM
    )
    assert (await _new("explicit"))[1]
    assert not (await _new("explicit"))[1]
    await _message("reply", "created", in_reply_to="m1", task_id="explicit")

    signals = []

    def on_message(_con, _pid, _ch, room):
        if room == ROOM:
            signals.append(room)

    await conn.add_listener(NOTIFY_CHANNEL, on_message)
    try:
        # The winner commits but both workers disappear *before* checkpoint().
        assert sorted(await asyncio.gather(decide_one(), decide_one())) == [False, True]
        await _fence(conn)
        assert len(signals) == 1
        assert await _cursor(conn, "created") == 0
        expected = ("fixture_a", True, 1, 1)
        assert await _assignment(conn, "explicit") == expected
        url = get_engine().url
        await close_engine()
        await init_engine(url.render_as_string(hide_password=False))
        await install_fixture()
        await asyncio.gather(drain(), drain())
        assert not await decide_one()
        await drain(now=utc_naive_now() + timedelta(seconds=10))
        await _fence(conn)
        assert len(signals) == 1
        assert await _assignment(conn, "explicit") == expected
        assert await _cursor(conn, "created") > 0
        journal = await conn.fetch("SELECT task, executor, outcome FROM dispatch_lab_decisions")
        assert len(journal) == 3
        assert {(row[0], row[1]) for row in journal} == {("explicit", "fixture_a")}
        assert sorted(row[2] for row in journal) == ["assigned", "linked", "linked"]
        assert await conn.fetchval("SELECT count(*) FROM room_tasks WHERE room=$1", ROOM) == 1
        print("PASS  two messages + reply card: 3 decisions / 1 task / 1 executor / 1 wake")
        print("PASS  two workers / engine restart before cursor / ID gap / replay: 0 extra wakes")
    finally:
        await conn.remove_listener(NOTIFY_CHANNEL, on_message)


async def _privacy(conn):
    calls = []
    for i, kind in enumerate(("private", "summary", "unknown")):
        await _message("excluded" + str(i), "forbidden", session="fixture_" + kind)
        assert await decide_one(classify=calls.append)
    assert not calls
    assert (
        await conn.fetchval("SELECT count(*) FROM dispatch_lab_decisions WHERE outcome='excluded'")
        == 3
    )
    await _message("solo", "new topic")
    assert await decide_one(classify=lambda text: calls.append(text) or text)
    assert calls == ["new topic"]
    await _message("solo2", "NEW TOPIC")
    await drain(now=utc_naive_now() + timedelta(seconds=10))
    await drain()
    rows = await conn.fetch(
        "SELECT task, executor FROM dispatch_lab_decisions WHERE task LIKE 'lab-%'"
    )
    assert len(rows) == 3 and len({r[0] for r in rows}) == 1
    assert await _assignment(conn, rows[0][0]) == ("fixture_b", True, 1, 1)
    print("PASS  private/summary/unknown: 0 classifier calls; orphan pair: 1 card, least busy")


async def _service(conn):
    ready = asyncio.Event()
    worker = asyncio.create_task(serve(ready))
    try:
        await asyncio.wait_for(ready.wait(), 10)
        start = monotonic()
        await _new("listener", project="Other")
        async with asyncio.timeout(14):
            while not (await _assignment(conn, "listener"))[0]:
                await asyncio.sleep(0.02)
        assert await _assignment(conn, "listener") == ("fixture_c", True, 1, 1)
        print(
            f"PASS  live LISTEN created -> assigned + notified: {(monotonic()-start)*1000:.0f} ms"
        )
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
    await claim(room=ROOM, task_id="listener", agent="fixture_c", lease_seconds=300)
    await drain(now=utc_naive_now() + timedelta(seconds=121))
    await drain(now=utc_naive_now() + timedelta(seconds=122))
    assert (
        await conn.fetchval("SELECT receipt FROM dispatch_lab_decisions WHERE task='listener'")
        == "accepted"
    )
    assert (
        await conn.fetchval(
            """SELECT count(*) FROM room_messages WHERE room=$1
        AND task_id='explicit' AND message_id LIKE 'lab-remind-%'""",
            ROOM,
        )
        == 1
    )
    print("PASS  actual claim recognized; only 1 timed reminder for an unclaimed task")


async def _faults(conn):
    from unittest.mock import patch

    from vera_shared.office.dispatch.lab import assignment

    # Both source insertion and decision processing are rollback-safe.
    insert = """INSERT INTO room_messages(room, message_id, from_agent, status, body)
                VALUES ($1, $2, 'fixture_unknown', 'info', 'fixture') RETURNING id"""
    tx = conn.transaction()
    await tx.start()
    absent = await conn.fetchval(insert, ROOM, "rolled-back")
    await tx.rollback()
    assert not await conn.fetchval(
        """
        SELECT count(*) FROM dispatch_lab_decisions WHERE source='message' AND sid=$1
    """,
        absent,
    )
    async with conn.transaction():
        late = await conn.fetchval(insert, ROOM, "late")
        newer, _ = await _message("early", session="fixture_unknown")
        await drain()
        assert newer["id"] > late
        # The lower ID is still invisible to the worker.
        assert await _cursor(conn, "message") == newer["id"]
    await drain()
    assert (
        await conn.fetchval(
            """
        SELECT outcome FROM dispatch_lab_decisions WHERE source='message' AND sid=$1
    """,
            late,
        )
        == "excluded"
    )
    assert await _cursor(conn, "message") == newer["id"]
    print("PASS  rolled-back input absent / lower ID committed later recovered")

    await _new("rollback")
    original = assignment._wake

    async def fail_after_write(*args):
        await original(*args)
        raise RuntimeError("fixture abort")

    with patch.object(assignment, "_wake", fail_after_write), suppress(RuntimeError):
        await decide_one()
    assert await _assignment(conn, "rollback") == (None, False, 0, 0)
    await checkpoint()
    before = await _cursor(conn, "created")
    await conn.execute("""UPDATE dispatch_lab_decisions
        SET arrived=arrived - interval '16 seconds' WHERE decided IS NULL""")
    await drain()
    assert await _cursor(conn, "created") > before
    assert (await _assignment(conn, "rollback"))[1:] == (True, 1, 1)
    assert (
        await conn.fetchval(
            """SELECT count(*) FROM room_messages
        WHERE room=$1 AND task_id='rollback' AND message_id LIKE 'lab-late-%'""",
            ROOM,
        )
        == 1
    )
    print("PASS  fault after wake write: 0 committed effects, 1 on retry, 1 overdue alert")


async def _protected(conn):
    await _new("busy", responsible="fixture_b")
    await _new("deps", depends_on=["not-done"])
    await _new("waiting")
    await conn.execute(
        """UPDATE room_tasks SET waiting_reason='fixture'
                          WHERE room=$1 AND task_id='waiting'""",
        ROOM,
    )
    await _new("held")
    await claim(room=ROOM, task_id="held", agent="fixture_b", lease_seconds=300)
    await _new("invalid", project="Unknown")
    await _new("blocked")
    await conn.execute(
        "UPDATE room_tasks SET status='blocked' WHERE room=$1 AND task_id='blocked'", ROOM
    )
    await drain()
    assert await _assignment(conn, "busy") == ("fixture_b", False, 0, 0)
    for tid in ("deps", "waiting", "held", "invalid", "blocked"):
        assert await _assignment(conn, tid) == (None, False, 0, 0)
    print("PASS  prior owner / dependencies / wait / lease / unknown project / block preserved")


async def _reconnect(conn):
    listeners = asyncio.Queue()
    resume = asyncio.Event()

    async def connect(**kw):
        await resume.wait()
        link = await asyncpg.connect(**kw)
        listeners.put_nowait(link)
        return link

    ready = asyncio.Event()
    resume.set()
    worker = asyncio.create_task(serve(ready, connect=connect))
    try:
        await asyncio.wait_for(ready.wait(), 10)
        resume.clear()
        ready.clear()
        await (await listeners.get()).close()
        await _new("offline", project="Other")
        assert await _assignment(conn, "offline") == (None, False, 0, 0)
        resume.set()
        await asyncio.wait_for(ready.wait(), 10)
        assert await _assignment(conn, "offline") == ("fixture_c", True, 1, 1)
        await claim(room=ROOM, task_id="offline", agent="fixture_c", lease_seconds=300)
        async with asyncio.timeout(5):
            while (
                await conn.fetchval(
                    "SELECT receipt FROM dispatch_lab_decisions WHERE task='offline'"
                )
                != "accepted"
            ):
                await asyncio.sleep(0.02)
        print("PASS  disconnected LISTEN / missed notification / automatic replay / claim wake")
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker


async def _continuous(conn):
    from unittest.mock import patch

    from vera_shared.office.dispatch.lab import engine

    await _new("deadline", project="Other")
    await drain()
    await conn.execute("""UPDATE dispatch_lab_decisions SET due=timezone('UTC',now()) - interval '1 second'
                          WHERE task='deadline' AND source='created'""")
    before = await _cursor(conn, "created")
    msg, _ = await _message("continuous-input", "project request")
    await _new("stream-0", refs=[{"kind": "source", "ref": "room-message:continuous-input"}])
    count = 0
    observed = {}
    original = engine.decide_one

    async def feed(**kw):
        nonlocal count
        if count and len(observed) < 4:
            row = await conn.fetchrow(
                """
                SELECT
                    (SELECT decided IS NOT NULL FROM dispatch_lab_decisions
                      WHERE source='message' AND sid=$1) AS message,
                    (SELECT through >= $1 FROM dispatch_lab_positions
                      WHERE source='message') AS message_cursor,
                    (SELECT through > $2 FROM dispatch_lab_positions
                      WHERE source='created') AS created_cursor,
                    EXISTS (SELECT 1 FROM room_messages WHERE room=$3 AND task_id='deadline'
                        AND message_id LIKE 'lab-remind-%') AS reminder
            """,
                msg["id"],
                before,
                ROOM,
            )
            for key, done in row.items():
                if done:
                    observed.setdefault(key, count)
        result = await original(**kw)
        if result:
            count += 1
            if count < 32:
                # Replenish before returning, so the queue never empties between decisions.
                await _new(f"stream-{count}")
        return result

    # Exactly one call. No listener can help the worker continue between batches.
    with patch.object(engine, "decide_one", feed):
        await asyncio.wait_for(drain(), 15)
    print(f"STREAM  observed before reads: {observed}, total decisions: {count}", flush=True)
    assert count == 33
    assert observed["message"] <= 2
    assert max(observed[k] for k in ("message_cursor", "created_cursor", "reminder")) <= 8
    assert (
        await conn.fetchval(
            """SELECT count(*) FROM room_messages WHERE room=$1
        AND task_id='deadline' AND message_id LIKE 'lab-remind-%'""",
            ROOM,
        )
        == 1
    )
    assert (
        await conn.fetchval("""SELECT count(*) FROM dispatch_lab_decisions
        WHERE source='created' AND task LIKE 'stream-%' AND outcome='assigned'""")
        == 32
    )
    print("PASS  sustained created stream: message, both cursors and overdue receipt within batch")


async def _between_creation_and_assignment(conn):
    from vera_shared.db.engine import get_session
    from vera_shared.office.dispatch.lab.requests import link_pending

    msg, _ = await _message("timer-race", "pending when another worker links")
    assert await decide_one()
    due = utc_naive_now() + timedelta(seconds=6)
    # First timer creates the card. A second timer runs before created can be assigned.
    async with get_session() as db:
        assert await link_pending(db, due)
    async with get_session() as db:
        assert not await link_pending(db, due)
    state = """SELECT outcome FROM dispatch_lab_decisions WHERE source='message' AND sid=$1"""
    assert await conn.fetchval(state, msg["id"]) == "pending"
    await drain()
    assert await conn.fetchval(state, msg["id"]) == "linked"
    tid = await conn.fetchval(
        "SELECT task FROM dispatch_lab_decisions WHERE source='message' AND sid=$1", msg["id"]
    )
    assert (await _assignment(conn, tid))[1:] == (True, 1, 1)
    print("PASS  second timer before created assignment: 1 linked task and wake")


async def exercise(conn):
    require_fixture()
    await install_fixture()
    await _first(conn)
    await _privacy(conn)
    await _service(conn)
    await _faults(conn)
    await _protected(conn)
    await _reconnect(conn)
    await _continuous(conn)
    await _between_creation_and_assignment(conn)


def test_room_dispatch_lab_pg(pg_schema_reset):
    import pytest

    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_DATABASE_URL to an isolated local vera_test")

    async def run():
        await close_engine()
        engine = await init_engine(url)
        try:
            require_fixture()
            async with engine.begin() as db:
                await pg_schema_reset(db)
            conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
            try:
                await exercise(conn)
            finally:
                await conn.execute("""
                    DROP TRIGGER IF EXISTS dispatch_lab_ready ON room_messages;
                    DROP TRIGGER IF EXISTS dispatch_lab_ready ON room_task_events;
                    DROP TRIGGER IF EXISTS dispatch_lab_claim ON room_task_events;
                    DROP FUNCTION IF EXISTS dispatch_lab_enqueue();
                    DROP TABLE IF EXISTS dispatch_lab_positions, dispatch_lab_decisions;
                """)
                await conn.close()
        finally:
            await close_engine()

    asyncio.run(run())
