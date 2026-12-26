"""Изоляция аренды по экземплярам (Офис v2, E0): principal × instance × epoch.

Под одним именем токена могут жить несколько экземпляров (два ноутбука, два таба,
переподключение). Каждый получает от сервера свой instance и пару (instance, epoch);
аренду ведёт ровно один экземпляр, старый — после reconnect или чужой — ничего не меняет.
Старые клиенты без instance работают в старом режиме и не делят аренду с новыми.
"""
from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio
from sqlalchemy import func, select

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]

ROOM, TASK = "main", "e0-lease"


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.delenv("ROOM_LEASE_INSTANCE_REQUIRED", raising=False)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models, models_room  # noqa: F401
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def _hello(principal: str = "claude", resume: str | None = None,
                 label: str | None = None) -> dict:
    from vera_shared.room.lease_instances import register_instance
    return await register_instance(principal=principal, label=label, resume=resume)


async def _claim(instance: str | None, *, agent: str = "claude", takeover: bool = False):
    from vera_shared.room.tasks import claim
    return await claim(room=ROOM, task_id=TASK, agent=agent, lease_seconds=600,
                       instance=instance, takeover=takeover)


async def _events(get_session, kind: str) -> int:
    from vera_shared.db.models_room import RoomTaskEventRow
    async with get_session() as s:
        return (await s.execute(select(func.count()).select_from(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == TASK, RoomTaskEventRow.kind == kind))).scalar_one()


async def test_server_issues_distinct_instances_for_one_token(pg_db):
    a, b = await _hello(label="acer"), await _hello(label="acer")
    assert a["instance_id"] != b["instance_id"]
    assert a["epoch"] == b["epoch"] == 1
    assert a["instance"] != b["instance"]


async def test_two_instances_racing_for_one_session_bind_it_once(pg_db):
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    from vera_shared.room.lease_instances import register_instance
    from vera_shared.room.lease_keys import SESSION_KEY

    first, second = await _hello(), await _hello()
    results = await asyncio.gather(
        register_instance(principal="claude", resume=first["instance"], session="Acer_Broker"),
        register_instance(principal="claude", resume=second["instance"], session="acer_broker"),
        return_exceptions=True,
    )
    accepted = [result for result in results if isinstance(result, dict)]
    refused = [result for result in results if isinstance(result, ValueError)]
    assert len(accepted) == len(refused) == 1
    assert "session label is already bound" in str(refused[0])
    async with pg_db() as db:
        rows = (await db.execute(select(RoomLeaseInstanceRow))).scalars().all()
        bound = [row for row in rows if SESSION_KEY in row.client_info]
        assert len(rows) == 2 and len(bound) == 1
        assert bound[0].instance_id == accepted[0]["instance_id"]


async def test_two_instances_of_one_agent_racing_claim_one_wins(pg_db):
    from vera_shared.room.tasks import TaskBusy

    a, b = await _hello(), await _hello()
    results = await asyncio.gather(_claim(a["instance"]), _claim(b["instance"]),
                                   return_exceptions=True)
    won = [r for r in results if isinstance(r, dict)]
    assert len(won) == 1
    assert sum(isinstance(r, TaskBusy) for r in results) == 1
    assert won[0]["holder_instance"] in (a["instance_id"], b["instance_id"])
    assert await _events(pg_db, "claimed") == 1


async def test_second_tab_of_same_token_cannot_renew_or_write(pg_db):
    from vera_shared.room.tasks import StaleLease, TaskBusy, update

    tab1, tab2 = await _hello(), await _hello()
    held = await _claim(tab1["instance"])
    with pytest.raises(TaskBusy, match="another instance"):
        await _claim(tab2["instance"])
    with pytest.raises(StaleLease):
        await update(room=ROOM, task_id=TASK, agent="claude",
                     fencing_token=held["fencing_token"], note="tab2 writes",
                     instance=tab2["instance"])
    renewed = await _claim(tab1["instance"])
    assert renewed["fencing_token"] == held["fencing_token"]
    assert await _events(pg_db, "heartbeat") == 0


async def test_reconnect_rebinds_lease_and_fences_the_old_connection(pg_db):
    from vera_shared.room.task_progress import progress
    from vera_shared.room.tasks import StaleLease, release

    old = await _hello()
    held = await _claim(old["instance"])
    new = await _hello(resume=old["instance"])
    assert new["instance_id"] == old["instance_id"]
    assert new["epoch"] == old["epoch"] + 1

    rebound = await _claim(new["instance"])
    assert rebound["fencing_token"] == held["fencing_token"] + 1
    assert rebound["holder_epoch"] == new["epoch"]
    assert await _events(pg_db, "rebind") == 1

    for instance, token in ((old["instance"], held["fencing_token"]),
                            (new["instance"], held["fencing_token"]),
                            (old["instance"], rebound["fencing_token"])):
        with pytest.raises(StaleLease):
            await progress(room=ROOM, task_id=TASK, agent="claude", fencing_token=token,
                           result="stale", instance=instance)
        with pytest.raises(StaleLease):
            await release(room=ROOM, task_id=TASK, agent="claude", fencing_token=token,
                          status="done", note="stale report", instance=instance)

    done = await release(room=ROOM, task_id=TASK, agent="claude",
                         fencing_token=rebound["fencing_token"], status="done",
                         note="final", instance=new["instance"])
    assert done["status"] == "done"
    assert await _events(pg_db, "done") == 1
    assert await _events(pg_db, "progress") == 0


async def test_resume_of_a_superseded_or_foreign_instance_is_refused(pg_db):
    from vera_shared.room.lease_check import StaleInstance

    first = await _hello()
    await _hello(resume=first["instance"])
    with pytest.raises(StaleInstance):
        await _hello(resume=first["instance"])
    with pytest.raises(StaleInstance):
        await _hello(principal="codex", resume=(await _hello())["instance"])


async def test_forged_handle_from_public_ids_is_refused(pg_db):
    from vera_shared.room.lease_check import StaleInstance

    real = await _hello()
    with pytest.raises(StaleInstance):
        await _claim(f"{real['instance_id']}~not-the-secret")


async def test_explicit_takeover_by_same_principal_fences_the_previous_instance(pg_db):
    from vera_shared.room.tasks import StaleLease, update

    lost, fresh = await _hello(), await _hello()
    held = await _claim(lost["instance"])
    taken = await _claim(fresh["instance"], takeover=True)
    assert taken["fencing_token"] == held["fencing_token"] + 1
    assert taken["holder_instance"] == fresh["instance_id"]
    with pytest.raises(StaleLease):
        await update(room=ROOM, task_id=TASK, agent="claude",
                     fencing_token=held["fencing_token"], note="late", instance=lost["instance"])


async def test_takeover_never_crosses_principals(pg_db):
    from vera_shared.room.tasks import TaskBusy

    await _claim((await _hello()).get("instance"))
    with pytest.raises(TaskBusy):
        await _claim((await _hello(principal="codex"))["instance"], agent="codex",
                     takeover=True)


async def test_legacy_client_cannot_share_an_instance_lease(pg_db):
    from vera_shared.room.tasks import StaleLease, TaskBusy, update

    inst = await _hello()
    held = await _claim(inst["instance"])
    with pytest.raises(TaskBusy, match="another instance"):
        await _claim(None)
    with pytest.raises(StaleLease):
        await update(room=ROOM, task_id=TASK, agent="claude",
                     fencing_token=held["fencing_token"], note="legacy write")


async def test_instance_client_does_not_silently_join_a_legacy_lease(pg_db):
    from vera_shared.room.tasks import StaleLease, TaskBusy, update

    legacy = await _claim(None)
    inst = await _hello()
    with pytest.raises(TaskBusy, match="another instance"):
        await _claim(inst["instance"])
    with pytest.raises(StaleLease):
        await update(room=ROOM, task_id=TASK, agent="claude",
                     fencing_token=legacy["fencing_token"], note="mixed",
                     instance=inst["instance"])
    upgraded = await _claim(inst["instance"], takeover=True)
    assert upgraded["fencing_token"] == legacy["fencing_token"] + 1


async def test_legacy_mode_keeps_old_behaviour(pg_db):
    from vera_shared.room.tasks import release

    first = await _claim(None)
    again = await _claim(None)
    assert again["fencing_token"] == first["fencing_token"]
    assert again["holder_instance"] is None
    await release(room=ROOM, task_id=TASK, agent="claude",
                  fencing_token=first["fencing_token"], status="done")
    assert await _events(pg_db, "done") == 1


async def test_canary_principal_must_present_an_instance(pg_db, monkeypatch):
    from vera_shared.room.tasks import TaskBusy

    monkeypatch.setenv("ROOM_LEASE_INSTANCE_REQUIRED", "claude")
    with pytest.raises(TaskBusy, match="room_instance_hello"):
        await _claim(None)
    assert (await _claim((await _hello())["instance"]))["status"] == "in_progress"


async def test_next_task_binds_the_lease_to_the_instance(pg_db):
    from vera_shared.room.task_queue import next_task
    from vera_shared.room.tasks import StaleLease, open_task, update

    await open_task(room=ROOM, task_id=TASK, agent="dot", title="t", paths=None,
                    auto_pickup=True)
    a, b = await _hello(), await _hello()
    got = await next_task(room=ROOM, agent="claude", project=None, lease_seconds=600,
                          session=None, account=None, instance=a["instance"])
    assert got is not None and got["holder_instance"] == a["instance_id"]
    with pytest.raises(StaleLease):
        await update(room=ROOM, task_id=TASK, agent="claude",
                     fencing_token=got["fencing_token"], note="b", instance=b["instance"])


async def test_one_handoff_receipt_for_two_accepting_instances(pg_db):
    from vera_shared.room import handoff, messages, tasks

    origin = await _hello()
    first, second = await _hello("dot"), await _hello("dot")
    for index in range(10):
        tid = TASK + str(index)
        await tasks.claim(room=ROOM, task_id=tid, agent="claude", lease_seconds=600, instance=origin["instance"])
        item = await handoff.offer(room=ROOM, task_id=tid, agent="claude", fencing_token=1,
                                   instance=origin["instance"], to_agent="dot")
        results = await asyncio.gather(*(
            handoff.accept(room=ROOM, task_id=tid, agent="dot", instance=peer["instance"],
                           offer_id=item["offer_id"]) for peer in (first, second)
        ), return_exceptions=True)
        assert sum(isinstance(r, handoff.HandoffError) for r in results) == 1
        assert sum(isinstance(r, dict) and r["fencing_token"] == 2 for r in results) == 1
    inbox, _ = await messages.inbox(room=ROOM, agent="claude", consumer="test", limit=100, since_id=None)
    receipts = [m for m in inbox if m["status"] == "info" and m["message_id"].startswith("accepted-")]
    assert len(receipts) == len({m["in_reply_to"] for m in receipts}) == 10


async def _expire(get_session) -> None:
    from datetime import timedelta

    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.timeutil import utc_naive_now
    async with get_session() as s:
        (await s.get(RoomTaskRow, (ROOM, TASK))).lease_until = utc_naive_now() - timedelta(seconds=1)


async def _behind_lock(get_session, *calls):
    """The calls queue on separate connections behind the row lock, in the given order."""
    from vera_shared.room.task_store import _locked
    async with get_session() as s:
        await _locked(s, ROOM, TASK)
        waiting = []
        for call in calls:
            waiting.append(asyncio.create_task(call))
            await asyncio.sleep(0.4)
        assert not any(task.done() for task in waiting)
    return await asyncio.gather(*waiting, return_exceptions=True)


async def test_wait_pin_cleanup_skips_an_in_flight_lease_change(pg_db):
    from datetime import timedelta

    from dashboard.absent_responsible import replace_absent
    from vera_shared.db.models_console import ConsoleStudioItemRow
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    from vera_shared.room.lease_instances import register_instance
    from vera_shared.timeutil import utc_naive_now

    absent = await register_instance(principal="dot", session="Parked", label="Parked")
    now = utc_naive_now()
    async with pg_db() as db:
        inst = await db.get(RoomLeaseInstanceRow, absent["instance_id"])
        inst.last_seen_at = now - timedelta(days=3)
        db.add(RoomTaskRow(room=ROOM, task_id=TASK, created_by="office_dashboard", project="muai", personal=False,
                           status="in_progress", responsible="Parked", auto_pickup=True, fencing_token=7,
                           waiting_until=now + timedelta(hours=1), waiting_reason="Проверка"))
        db.add(ConsoleStudioItemRow(kind="office_pm", id=TASK, body={
            "state": "ready", "project": "muai", "responsible": "Parked", "executor_principal": "dot",
        }))

    async with pg_db() as db:
        row = await db.get(RoomTaskRow, (ROOM, TASK), with_for_update=True)
        assert await asyncio.wait_for(replace_absent(now), timeout=5) == []
        assert row.fencing_token == 7 and row.responsible == "Parked"

    assert await replace_absent(now) == [TASK]
    assert await replace_absent(now) == []
    async with pg_db() as db:
        row = await db.get(RoomTaskRow, (ROOM, TASK))
        assert row.fencing_token == 8 and row.responsible is None


@pytest.mark.parametrize("holder_first", [True, False])
async def test_late_write_and_another_claim_never_both_win(pg_db, holder_first):
    from vera_shared.room.tasks import StaleLease, TaskBusy, update

    mine, other = await _hello(), await _hello("codex")
    await _claim(mine["instance"])
    await _expire(pg_db)
    late = update(room=ROOM, task_id=TASK, agent="claude", fencing_token=1, note="late", instance=mine["instance"])
    seize = _claim(other["instance"], agent="codex")
    results = await _behind_lock(pg_db, *((late, seize) if holder_first else (seize, late)))
    won, lost = results
    assert (won["lease_holder"], won["fencing_token"]) == (("claude", 1) if holder_first else ("codex", 2))
    assert isinstance(lost, TaskBusy if holder_first else StaleLease)


async def test_late_write_races_the_watchdog_and_keeps_the_card(pg_db):
    from datetime import timedelta

    from vera_shared.room import watchdog
    from vera_shared.room.tasks import update
    from vera_shared.timeutil import utc_naive_now

    mine = await _hello()
    await _claim(mine["instance"])
    await _expire(pg_db)
    freed, late = await _behind_lock(
        pg_db, watchdog.check_task(ROOM, TASK, utc_naive_now() + timedelta(hours=3)),
        update(room=ROOM, task_id=TASK, agent="claude", fencing_token=1, note="late", instance=mine["instance"]))
    assert [a.kind for a in freed] == ["lease_expired", "watchdog_action"]
    assert (late["lease_holder"], late["status"], late["fencing_token"]) == ("claude", "in_progress", 1)
    assert await _events(pg_db, "rebind") == 1
