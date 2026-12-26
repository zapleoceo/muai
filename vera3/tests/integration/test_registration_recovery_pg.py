"""Races of self-recovery and of forgetting silent sessions on Postgres: row locks decide, SQLite cannot show it."""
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
    from vera_shared.room.lease_check import StaleInstance, resolve_instance
    found = []
    for item in issued:
        try:
            async with pg_db() as db:
                found.append((await resolve_instance(db, "dot", item["instance"])).epoch)
        except StaleInstance:
            pass
    return found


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
    from vera_shared.room.lease_check import StaleInstance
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
    from vera_shared.room.lease_keys import SESSION_KEY
    from vera_shared.room.lease_names import RegistrationConflict
    first = await _dot()
    back, freed = await asyncio.gather(
        _dot(recovery=first["recovery_key"]),
        session_release.free_session(registration_reference(first["instance_id"], 1)), return_exceptions=True)
    row = await _row(pg_db)
    if isinstance(back, dict):
        assert isinstance(freed, HTTPException) and row.client_info[SESSION_KEY] == "DOT"
    else:
        assert isinstance(back, RegistrationConflict) and SESSION_KEY not in row.client_info


async def _dev(principal="codex", session="Dev", **kw):
    from vera_shared.room.lease_instances import register_instance
    return await register_instance(principal=principal, session=session, label=session, **kw)


async def _silence(pg_db, days=3):
    from vera_shared.db.models_office_registry import OfficeExecutorRow
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    from vera_shared.timeutil import utc_naive_now
    async with pg_db() as db:
        for model in (OfficeExecutorRow, RoomLeaseInstanceRow):
            await db.execute(update(model).values(last_seen_at=utc_naive_now() - timedelta(days=days)))
        await db.commit()


async def _instances(pg_db):
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    async with pg_db() as db:
        return set(await db.scalars(select(RoomLeaseInstanceRow.instance_id)))


async def _wait_for_a_lock(pg_db):
    from sqlalchemy import text
    async with pg_db() as other:
        for _ in range(200):
            if await other.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                                       "AND datname = current_database()")):
                return
            await other.rollback()  # The activity view is fixed for a transaction.
            await asyncio.sleep(0.02)
    raise AssertionError("the call never waited for the row")


async def test_forgetting_removes_every_trace_and_frees_the_card(pg_db):
    from vera_shared.db.models_office_access import OfficeAccessResultRow
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_office_registry import (
        OfficeExecutorEventRow,
        OfficeExecutorReportRow,
        OfficeExecutorRow,
        OfficeProbeRow,
    )
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import tasks
    from vera_shared.room.session_forget import forget_silent
    from vera_shared.timeutil import utc_naive_now
    first, now = await _dev(), utc_naive_now()
    ident = first["instance_id"]
    keep = await _dot()
    await tasks.claim(room="main", task_id="work", agent="codex", title="t", lease_seconds=600, session="Dev",
                      instance=first["instance"])
    async with pg_db() as db:
        (await db.get(RoomTaskRow, ("main", "work"))).lease_until = now - timedelta(days=3)
        db.add(OfficeExecutorRow(executor_id=ident, principal="codex", epoch=1, runtime="r", machine="m",
                                 status="offline"))
        await db.flush()
        db.add_all([
            OfficeExecutorEventRow(executor_id=ident, kind="hello"), OfficeExecutorReportRow(executor_id=ident, body={}),
            OfficeProbeRow(probe_id="p", executor_id=ident, epoch=1, challenge_sha256="0", expires_at=now),
            OfficeOfferRow(offer_id="o", room="main", task_id="work", executor_id=ident, round=1, offer_epoch=1,
                           state="expired", expires_at=now)])
        await db.commit()
    await _silence(pg_db)
    assert await forget_silent() == {"sessions": 1, "cards": 1}
    assert await _instances(pg_db) == {keep["instance_id"]}  # DOT is silent for as long and stays.
    async with pg_db() as db:
        card = await db.get(RoomTaskRow, ("main", "work"))
        assert (card.status, card.auto_pickup, card.holder_instance) == ("open", True, None)
        for model in (OfficeExecutorRow, OfficeExecutorEventRow, OfficeExecutorReportRow, OfficeProbeRow,
                      OfficeOfferRow, OfficeAccessResultRow):
            assert not list(await db.scalars(select(model)))


async def test_forgetting_keeps_the_effort_the_waits_the_personal_card_and_the_handoff(pg_db):
    from dashboard.console.task_effort import task_effort
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.room import handoff, session_runs, tasks
    from vera_shared.room.session_forget import forget_silent
    from vera_shared.timeutil import utc_naive_now
    now, past = utc_naive_now(), utc_naive_now() - timedelta(days=3)
    dev, sender = await _dev(), await _dev(session="Sender")
    cards = {"work": {}, "paused": {"waiting_decision_owner": "owner", "waiting_reason": "Пауза"},
             "timer": {"waiting_until": now + timedelta(days=2), "waiting_reason": "Замер"},
             "private": {"personal": True}, "offered": {"status": "blocked"}}
    for key, fields in cards.items():
        who, name = (sender, "Sender") if key == "offered" else (dev, "Dev")
        held = await tasks.claim(room="main", task_id=key, agent="codex", title=key, lease_seconds=600, session=name,
                                 instance=who["instance"])
        if key == "work":
            for state in ("start", "stop"):
                await session_runs.report_run(room="main", task_id=key, agent="codex",
                                          fencing_token=held["fencing_token"], state=state, instance=who["instance"])
        if key == "offered":
            await handoff.offer(room="main", task_id=key, agent="codex", fencing_token=held["fencing_token"],
                                to_agent="claude", instance=who["instance"])
        async with pg_db() as db:
            await db.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == key).values(lease_until=past, **fields))
            await db.commit()
    async with pg_db() as db:
        for minute, row in enumerate(await db.scalars(select(RoomTaskEventRow).order_by(RoomTaskEventRow.id))):
            row.at = past - timedelta(minutes=60 - minute)
        await db.execute(update(RoomTaskRow).values(created_at=past - timedelta(hours=2)))
        await db.commit()
    await _silence(pg_db)
    moment = utc_naive_now()

    async def state():
        async with pg_db() as db:
            rows = {row.task_id: {column.name: getattr(row, column.name) for column in RoomTaskRow.__table__.columns}
                    for row in await db.scalars(select(RoomTaskRow))}
            events = {row.id: (row.kind, row.agent, row.session, row.data, row.at)
                      for row in await db.scalars(select(RoomTaskEventRow))}
            return rows, events, await task_effort(db, "main", "work", moment)

    rows, events, effort = await state()
    assert effort["performers"] == ["Dev"] and effort["work_seconds"] == 60
    assert await forget_silent() == {"sessions": 1, "cards": 3}
    after, journal, still = await state()
    assert {ident: journal[ident] for ident in events} == events
    assert (still["performers"], still["work_seconds"], still["tokens"]) == (
        effort["performers"], effort["work_seconds"], effort["tokens"])
    assert after["private"] == rows["private"] and after["offered"] == rows["offered"]
    for key in ("paused", "timer"):
        for name in ("waiting_until", "waiting_reason", "waiting_decision_owner"):
            assert after[key][name] == rows[key][name]
    assert await _instances(pg_db) == {sender["instance_id"]}


async def test_a_replaced_broker_is_removed_and_the_current_one_stays(pg_db):
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    from vera_shared.room.lease_instances import register_instance
    from vera_shared.room.session_forget import forget_silent
    from vera_shared.timeutil import utc_naive_now
    old = await register_instance(principal="broker-codex")
    new = await register_instance(principal="broker-codex")
    async with pg_db() as db:
        await db.execute(update(RoomLeaseInstanceRow).where(
            RoomLeaseInstanceRow.instance_id == old["instance_id"]).values(
                last_seen_at=utc_naive_now() - timedelta(minutes=10)))
        await db.commit()
    assert await forget_silent() == {"sessions": 1, "cards": 0}
    assert await _instances(pg_db) == {new["instance_id"]}


@pytest.mark.parametrize("busy", ["instance", "card"])
async def test_a_busy_row_is_skipped_without_waiting(pg_db, busy):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room.lease_check import verified_for_update
    from vera_shared.room.session_forget import forget_silent
    from vera_shared.room.task_store import _locked
    first = await _dev()
    async with pg_db() as db:
        db.add(RoomTaskRow(room="main", task_id="work", title="t", created_by="x", status="in_progress",
                           lease_holder="codex", holder_instance=first["instance_id"], holder_session="Dev"))
        await db.commit()
    await _silence(pg_db)
    async with pg_db() as db:
        if busy == "instance":
            await verified_for_update(db, "codex", first["instance"])
        else:
            await _locked(db, "main", "work")
        assert await asyncio.wait_for(forget_silent(), 10) == {}
    assert await _instances(pg_db) == {first["instance_id"]}
    assert await forget_silent() == {"sessions": 1, "cards": 1}


async def test_contact_racing_two_passes_either_keeps_the_row_or_finds_it_gone(pg_db):
    from vera_shared.room.lease_check import StaleInstance, resolve_instance
    from vera_shared.room.passport_poll import touch
    from vera_shared.room.session_forget import forget_silent
    for n in range(12):
        one = await _dev(session=f"Dev{n}")
        await _silence(pg_db)
        _, *passes = await asyncio.gather(touch("codex", one["instance"]), forget_silent(), forget_silent())
        gone = sum(done.get("sessions", 0) for done in passes)
        assert gone in (0, 1) and (one["instance_id"] in await _instances(pg_db)) == (gone == 0)
        try:
            async with pg_db() as db:
                await resolve_instance(db, "codex", one["instance"])
            assert gone == 0
        except StaleInstance:
            assert gone == 1
        await _silence(pg_db)
        await forget_silent()


@pytest.mark.parametrize("entry", ["resume", "recovery", "new"])
async def test_an_entry_that_waited_for_the_removal_gets_a_new_registration(pg_db, monkeypatch, entry):
    """The removal holds the row and the name. The entry starts meanwhile and must succeed at its first call."""
    from vera_shared.room import session_forget
    first = await _dev(issue_recovery=True)
    await _silence(pg_db)
    reached, go = asyncio.Event(), asyncio.Event()
    real = session_forget.return_cards

    async def slow(*args):
        reached.set()
        await go.wait()
        return await real(*args)

    monkeypatch.setattr(session_forget, "return_cards", slow)
    removal = asyncio.create_task(session_forget.forget_silent())
    await asyncio.wait_for(reached.wait(), 10)
    call = asyncio.create_task(_dev(**{"resume": {"resume": first["instance"]}, "new": {},
                                          "recovery": {"recovery": first["recovery_key"]}}[entry]))
    try:
        await _wait_for_a_lock(pg_db)
    finally:
        go.set()
    assert await removal == {"sessions": 1, "cards": 0}
    back = await call
    assert back["epoch"] == 1 and await _instances(pg_db) == {back["instance_id"]} != {first["instance_id"]}


async def test_parallel_returns_of_a_removed_session_leave_one_owner_of_the_name(pg_db):
    from vera_shared.room.lease_names import RegistrationConflict
    from vera_shared.room.session_forget import forget_silent
    first = await _dev()
    await _silence(pg_db)
    assert await forget_silent() == {"sessions": 1, "cards": 0}
    results = await asyncio.gather(*(_dev(resume=first["instance"]) for _ in range(4)), return_exceptions=True)
    assert sum(isinstance(r, dict) for r in results) == 1
    assert all(isinstance(r, dict | RegistrationConflict) for r in results)
    assert len(await _instances(pg_db)) == 1
