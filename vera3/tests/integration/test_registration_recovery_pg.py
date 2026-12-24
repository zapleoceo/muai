"""Races of self-recovery and of the archive on Postgres: row locks decide, SQLite cannot show it."""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, update

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models, models_console, models_room  # noqa: F401
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def _dot(**kw):
    from vera_shared.room.lease_instances import register_instance
    return await register_instance(principal="dot", session="DOT", label="DOT", issue_recovery=True, **kw)


async def _live(pg_db, *issued):
    from vera_shared.room.lease_instances import StaleInstance, resolve_instance
    found = []
    for item in issued:
        try:
            async with pg_db() as db:
                found.append((await resolve_instance(db, "dot", item["instance"])).epoch)
        except StaleInstance:
            pass
    return found


async def _office_at_work(pg_db):
    """The archive needs a fresh contact and a fresh card, otherwise it does not trust the data."""
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room.lease_instances import register_instance
    from vera_shared.timeutil import utc_naive_now
    await register_instance(principal="watch", session="Watch")
    async with pg_db() as db:
        db.add(RoomTaskRow(room="main", task_id="fresh", title="t", status="done", created_by="watch",
                           updated_at=utc_naive_now()))
        await db.commit()


async def _silence(pg_db):
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    from vera_shared.timeutil import utc_naive_now
    async with pg_db() as db:
        await db.execute(update(RoomLeaseInstanceRow).where(RoomLeaseInstanceRow.principal == "dot").values(last_seen_at=utc_naive_now() - timedelta(days=2)))
        await db.commit()


async def _row(pg_db):
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    async with pg_db() as db:
        return await db.scalar(select(RoomLeaseInstanceRow).where(RoomLeaseInstanceRow.principal == "dot"))


async def test_parallel_recoveries_leave_one_live_handle(pg_db):
    first = await _dot()
    issued = await asyncio.gather(*(_dot(recovery=first["recovery_key"]) for _ in range(5)))
    assert sorted(x["epoch"] for x in issued) == [2, 3, 4, 5, 6]
    assert {x["instance_id"] for x in issued} == {first["instance_id"]}
    assert await _live(pg_db, first, *issued) == [6]


async def test_recovery_against_resume_of_the_old_handle(pg_db):
    from vera_shared.room.lease_instances import StaleInstance
    first = await _dot()
    results = await asyncio.gather(_dot(recovery=first["recovery_key"]), _dot(resume=first["instance"]),
                                   return_exceptions=True)
    assert all(isinstance(r, dict | StaleInstance) for r in results)
    issued = [r for r in results if isinstance(r, dict)]
    assert await _live(pg_db, first, *issued) == [max(r["epoch"] for r in issued)]


async def test_owner_release_against_recovery_never_leaves_two_owners(pg_db):
    from dashboard.console import session_release
    from dashboard.console.registrations import registration_reference
    from fastapi import HTTPException
    from vera_shared.room.lease_instances import SESSION_KEY, RegistrationConflict
    first = await _dot()
    back, freed = await asyncio.gather(
        _dot(recovery=first["recovery_key"]),
        session_release.free_session(registration_reference(first["instance_id"], 1)), return_exceptions=True)
    row = await _row(pg_db)
    if isinstance(back, dict):
        assert isinstance(freed, HTTPException) and row.client_info[SESSION_KEY] == "DOT"
    else:
        assert isinstance(back, RegistrationConflict) and SESSION_KEY not in row.client_info


async def test_archive_skips_an_instance_that_is_calling_right_now(pg_db):
    from vera_shared.office.pm_presence import ARCHIVED_KEY
    from vera_shared.room.lease_instances import verified_for_update
    from vera_shared.room.registration_cleanup import archive_inactive
    await _office_at_work(pg_db)
    first = await _dot()
    await _silence(pg_db)
    async with pg_db() as db:  # An unfinished call of this instance holds its row.
        await verified_for_update(db, "dot", first["instance"])
        assert await asyncio.wait_for(archive_inactive(), 10) == {}
    assert ARCHIVED_KEY not in (await _row(pg_db)).client_info
    assert await archive_inactive() == {"expired": 1}


async def test_heartbeat_racing_the_archive_always_leaves_the_agent_listed(pg_db):
    from vera_shared.office.pm_presence import is_archived
    from vera_shared.room.passport_poll import after_write
    from vera_shared.room.registration_cleanup import archive_inactive
    from vera_shared.room.source_kind import AGENT, writing_as
    await _office_at_work(pg_db)
    first = await _dot()
    for _ in range(5):
        await _silence(pg_db)
        with writing_as(AGENT):
            await asyncio.gather(after_write("dot", first["instance"]), archive_inactive(), archive_inactive())
        row = await _row(pg_db)
        assert not is_archived(row.client_info, row.last_seen_at)
    assert await _live(pg_db, first) == [1]


@pytest.mark.parametrize("contact", ["touch", "resume"])
async def test_a_call_that_waited_for_the_archive_is_later_than_its_mark(pg_db, contact):
    """The call starts before the mark is set and gets the row lock only after the archive commits."""
    from sqlalchemy import text
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    from vera_shared.office.pm_presence import ARCHIVED_KEY, is_archived
    from vera_shared.room.passport_poll import touch
    from vera_shared.timeutil import utc_naive_now
    first = await _dot()
    await _silence(pg_db)
    async with pg_db() as db:
        row = await db.scalar(select(RoomLeaseInstanceRow).where(
            RoomLeaseInstanceRow.instance_id == first["instance_id"]).with_for_update())
        call = asyncio.create_task(touch("dot", first["instance"]) if contact == "touch"
                                   else _dot(resume=first["instance"]))
        async with pg_db() as other:
            for _ in range(200):
                if await other.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                                           "AND datname = current_database()")):
                    break
                await other.rollback()  # The activity view is fixed for a transaction.
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("the call never waited for the row")
        row.client_info = {**row.client_info, ARCHIVED_KEY: {"at": utc_naive_now().isoformat(), "reason": "expired"}}
        await db.commit()
    await call
    row = await _row(pg_db)
    assert ARCHIVED_KEY in row.client_info and not is_archived(row.client_info, row.last_seen_at)


async def test_touch_racing_the_archive_always_leaves_the_agent_listed(pg_db):
    from vera_shared.office.pm_presence import is_archived
    from vera_shared.room.passport_poll import touch
    from vera_shared.room.registration_cleanup import archive_inactive
    await _office_at_work(pg_db)
    first = await _dot()
    for _ in range(12):
        await _silence(pg_db)
        await asyncio.gather(touch("dot", first["instance"]), archive_inactive())
        row = await _row(pg_db)
        assert not is_archived(row.client_info, row.last_seen_at)
