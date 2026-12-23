"""Plan and archive of stale registrations: a dry run changes nothing, live sessions and history stay."""
from __future__ import annotations

import hashlib
from datetime import timedelta

import pytest
from dashboard import watchdog_loop
from dashboard.console.registrations import archived_count, registrations
from sqlalchemy import func, select, update
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.room import registration_cleanup as cleanup
from vera_shared.room import tasks
from vera_shared.room.lease_instances import (
    ARCHIVED_KEY,
    SESSION_KEY,
    RegistrationConflict,
    StaleInstance,
    register_instance,
    resolve_instance,
)
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
KEY = "k" * 40


async def _age(sqlite_db, issued, days):
    async with sqlite_db() as db:
        await db.execute(update(Instance).where(Instance.instance_id == issued["instance_id"])
                         .values(last_seen_at=utc_naive_now() - timedelta(days=days)))
        await db.commit()


async def _fixture(sqlite_db):
    """Thirteen registrations of five clients, like the chaotic list: duplicates, revoked, silent, live."""
    made = {}
    made["live"] = await register_instance(principal="dot", session="DOT", label="DOT",
                                           recovery_sha256=hashlib.sha256(KEY.encode()).hexdigest())
    for n in range(6):  # Old sessions of one machine label, without session names.
        made[f"old{n}"] = await register_instance(principal="claude", label="Acer Broker",
                                                  client_info={"executor_model": "m-1"})
        await _age(sqlite_db, made[f"old{n}"], 30 + n)
    made["fresh_acer"] = await register_instance(principal="claude", label="Acer Broker")
    made["lease"] = await register_instance(principal="claude", session="Worker", label="Worker")
    await tasks.claim(room="main", task_id="held", agent="claude", title="Работа", lease_seconds=600,
                      session="Worker", instance=made["lease"]["instance"])
    await _age(sqlite_db, made["lease"], 40)
    made["disabled"] = await register_instance(principal="claude", session="Off", label="Off")
    async with sqlite_db() as db:
        db.add(Reg(executor_id=made["disabled"]["instance_id"], principal="claude", epoch=1,
                   runtime="Room MCP", machine="cloud", status="disabled"))
        await db.commit()
    await _age(sqlite_db, made["disabled"], 40)
    made["revoked"] = await register_instance(principal="codex")  # no name, no session
    await _age(sqlite_db, made["revoked"], 1)
    made["silent_keyed"] = await register_instance(principal="dot", session="Duet", label="Duet",
                                                   recovery_sha256=hashlib.sha256(KEY.encode()).hexdigest())
    await _age(sqlite_db, made["silent_keyed"], 9)
    made["silent"] = await register_instance(principal="codex", session="Dev", label="Dev")
    await _age(sqlite_db, made["silent"], 9)
    return made


def _by_id(plan):
    return {d.instance_id: d.decision for d in plan.decisions}


async def test_dry_run_plan_aggregates_and_changes_nothing(sqlite_db):
    made = await _fixture(sqlite_db)
    async with sqlite_db() as db:
        before = [(r.instance_id, r.epoch, r.secret_sha256, dict(r.client_info)) for r in await db.scalars(select(Instance))]
        plan = await cleanup.build_plan(db)
        after = [(r.instance_id, r.epoch, r.secret_sha256, dict(r.client_info)) for r in await db.scalars(select(Instance))]
    assert before == after
    got = _by_id(plan)
    ids = {name: item["instance_id"] for name, item in made.items()}
    assert got[ids["live"]] == "keep:recent" and got[ids["fresh_acer"]] == "keep:recent"
    assert got[ids["lease"]] == "keep:live_lease" and got[ids["disabled"]] == "keep:disabled"
    assert got[ids["revoked"]] == "archive:revoked"
    assert {got[ids[f"old{n}"]] for n in range(6)} == {"archive:superseded"}
    assert got[ids["silent"]] == "archive:expired" and got[ids["silent_keyed"]] == "archive:expired"
    summary = plan.summary()
    assert (summary["total"], summary["to_archive"], summary["remain"]) == (13, 9, 4)
    assert summary["duplicated_identities"] == 1
    assert summary["duplicates_top"]["claude/label:acer broker"] == {"archive": 6, "keep": 1}
    assert summary["frees_names"] == 7  # six old Acer rows and Dev; Duet keeps its keyed name
    text = str(plan.rows())
    for item in made.values():
        assert item["instance"] not in text


async def test_archive_hides_kills_handles_and_keeps_history(sqlite_db):
    made = await _fixture(sqlite_db)
    async with sqlite_db() as db:
        events = await db.scalar(select(func.count()).select_from(RoomTaskEventRow))
    result = await cleanup.archive_expired(limit=100)
    assert result["archived"] == 9 and result["skipped"] == 0
    async with sqlite_db() as db:
        assert await db.scalar(select(func.count()).select_from(Instance)) == 13  # nothing deleted
        assert await db.scalar(select(func.count()).select_from(RoomTaskEventRow)) == events
        assert (await db.get(RoomTaskRow, ("main", "held"))).holder_instance == made["lease"]["instance_id"]
        listed = {r.raw_label for r in await registrations(db, utc_naive_now())}
        assert listed == {"DOT", "Acer Broker", "Worker", "Off"}
        assert len(await registrations(db, utc_naive_now(), include_archived=True)) == 13
        assert await archived_count(db) == 9
        audit = list(await db.scalars(select(Item).where(Item.kind == cleanup.AUDIT)))
        assert len(audit) == 9
        silent = await db.get(Instance, made["silent"]["instance_id"])
        assert silent.label is None and SESSION_KEY not in silent.client_info and silent.client_info[ARCHIVED_KEY]
        keyed = await db.get(Instance, made["silent_keyed"]["instance_id"])
        assert keyed.client_info[SESSION_KEY] == "Duet" and keyed.client_info[ARCHIVED_KEY]
    for name in ("silent", "silent_keyed", "old0"):
        with pytest.raises(StaleInstance):
            async with sqlite_db() as db:
                await resolve_instance(db, made[name]["principal"], made[name]["instance"])
    async with sqlite_db() as db:
        assert await resolve_instance(db, "dot", made["live"]["instance"])
        assert await resolve_instance(db, "claude", made["lease"]["instance"])
    # A freed name is free again; a keyed name returns only to its key and leaves the archive.
    assert (await register_instance(principal="codex", session="Dev", label="Dev"))["instance_id"]
    with pytest.raises(RegistrationConflict):
        await register_instance(principal="dot", session="Duet", label="Duet")
    back = await register_instance(principal="dot", session="Duet", label="Duet", recovery=KEY)
    assert back["instance_id"] == made["silent_keyed"]["instance_id"]
    async with sqlite_db() as db:
        assert ARCHIVED_KEY not in (await db.get(Instance, back["instance_id"])).client_info
    again = await cleanup.archive_expired(limit=100)
    assert again["archived"] == 0  # Idempotent: nothing left to do.


async def test_a_session_that_came_back_after_the_plan_is_not_archived(sqlite_db):
    stale = await register_instance(principal="codex", session="Dev", label="Dev")
    await _age(sqlite_db, stale, 9)
    async with sqlite_db() as db:
        plan = await cleanup.build_plan(db)
    (decision,) = plan.decisions
    assert decision.to_archive
    back = await register_instance(principal="codex", session="Dev", resume=stale["instance"])
    assert not await cleanup._archive_one(decision.instance_id, decision.epoch, "expired",
                                          cleanup.ARCHIVE_AFTER, "test")
    async with sqlite_db() as db:
        assert await resolve_instance(db, "codex", back["instance"])


async def test_limit_bounds_one_pass(sqlite_db):
    for n in range(5):
        issued = await register_instance(principal="codex", session=f"s{n}", label=f"s{n}")
        await _age(sqlite_db, issued, 30)
    first = await cleanup.archive_expired(limit=2)
    assert (first["archived"], first["candidates"]) == (2, 5)
    assert (await cleanup.archive_expired(limit=10))["archived"] == 3


async def test_watchdog_pass_is_off_without_the_flag(sqlite_db, monkeypatch):
    issued = await register_instance(principal="codex", session="Dev", label="Dev")
    await _age(sqlite_db, issued, 30)
    monkeypatch.delenv("OFFICE_REGISTRATION_AUTOARCHIVE", raising=False)
    await watchdog_loop.registration_cleanup_pass()
    async with sqlite_db() as db:
        assert await archived_count(db) == 0
    monkeypatch.setenv("OFFICE_REGISTRATION_AUTOARCHIVE", "on")
    await watchdog_loop.registration_cleanup_pass()
    async with sqlite_db() as db:
        assert await archived_count(db) == 1
