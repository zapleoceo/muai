"""E4 на живом Postgres (Dot room #8903): одна сериализация задачи для accept и ручного
claim, атомарная перепроверка и расход ёмкости, повтор после потери ACK без новой аренды,
снятие канарейки сразу закрывает accept. Только синтетика: доступ к проекту — заглушка."""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy import text as sa_text

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
INFRA = Path(__file__).resolve().parents[2] / "infra"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_e4_synthetic import (
    accept_offer,
    offered,
    open_task,
    outcome,
    ready_executor,
    router,
    set_policy,
)

MIGRATION = INFRA / "migrations" / "076_office_offers.sql"

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


def _statements(path: Path) -> list[str]:
    body = "\n".join(ln.split("--", 1)[0] for ln in path.read_text(encoding="utf-8").splitlines()
                     if not ln.lstrip().startswith("\\"))
    return [s.strip() for s in body.split(";")
            if s.strip() and s.strip().upper() not in ("BEGIN", "COMMIT")
            and not s.strip().upper().startswith("SET LOCAL")]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    # под нагрузкой CI решение роутера дольше боевых 0,5 с; таймаут здесь не проверяется
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def test_migration_076_is_idempotent(pg_db):
    from vera_shared.db.engine import get_engine

    async with get_engine().begin() as conn:
        await conn.execute(sa_text("DROP TABLE office_offers"))
        await conn.execute(sa_text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())"))
        for _ in range(2):
            for stmt in _statements(MIGRATION):
                await conn.execute(sa_text(stmt))
        indexes = set((await conn.execute(sa_text(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'office_offers'"))).scalars())
        applied = (await conn.execute(sa_text(
            "SELECT count(*) FROM schema_migrations WHERE version = '076_office_offers'"
        ))).scalar_one()
    assert "uq_office_offers_accepted" in indexes and applied == 1


async def test_live_offer_is_independent_of_recorded_shadow_rounds(pg_db, monkeypatch):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import live, shadow

    await ready_executor()
    await set_policy(pg_db, ["claude"])
    await open_task(pg_db, "canary")
    async with pg_db() as s:
        task = await s.get(RoomTaskRow, ("main", "canary"))
        now = task.created_at + timedelta(seconds=1)
    monkeypatch.setattr(shadow, "utc_naive_now", lambda: now)
    monkeypatch.setattr(live, "utc_naive_now", lambda: now)
    assert await shadow.shadow_pass(router()) == 1
    assert await shadow.shadow_pass(router()) == 0
    assert await live.live_pass(router()) == 1
    assert await live.live_pass(router()) == 0


async def test_offer_is_delivered_and_accepted_once(pg_db):
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.office.registry import probing

    handle = await ready_executor()
    await set_policy(pg_db, ["claude"])
    await open_task(pg_db, "t1")
    offer = await offered(pg_db, "t1")
    waited = await probing.office_wait("claude", handle)
    assert [o["offer_id"] for o in waited["offers"]] == [offer.offer_id]
    results = await asyncio.gather(*(accept_offer(handle, offer) for _ in range(3)))
    assert len(set(results)) == 1 and results[0].fencing_token == 1
    async with pg_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        kinds = (await s.execute(select(RoomTaskEventRow.kind).where(
            RoomTaskEventRow.task_id == "t1"))).scalars().all()
    assert (task.lease_holder, task.holder_instance) == ("claude", handle.split("~")[0])
    assert kinds.count("offer_accepted") == 1 and kinds.count("claimed") == 1


async def test_replay_after_lost_ack_does_not_extend_or_reissue(pg_db):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.ports.executor import OfferLost
    from vera_shared.room.lease_instances import register_instance

    handle = await ready_executor()
    await set_policy(pg_db, ["claude"])
    await open_task(pg_db, "t1")
    offer = await offered(pg_db, "t1")
    first = await accept_offer(handle, offer)
    async with pg_db() as s:
        lease_until = (await s.get(RoomTaskRow, ("main", "t1"))).lease_until
    assert await accept_offer(handle, offer) == first
    async with pg_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
    assert (task.lease_until, task.fencing_token) == (lease_until, first.fencing_token)
    resumed = (await register_instance(principal="claude", resume=handle))["instance"]
    with pytest.raises(OfferLost):
        await accept_offer(resumed, offer)


async def test_accept_and_manual_claim_serialize_on_the_task(pg_db):
    from vera_shared.office.ports.executor import OfferLost
    from vera_shared.room import tasks
    from vera_shared.room.task_errors import TaskBusy

    handle = await ready_executor()
    await set_policy(pg_db, ["claude"])
    for n in range(5):
        await open_task(pg_db, f"t{n}")
        offer = await offered(pg_db, f"t{n}")
        got = await asyncio.gather(
            outcome(accept_offer(handle, offer)),
            outcome(tasks.claim(room="main", task_id=f"t{n}", agent="dot",
                                 lease_seconds=600)))
        winners = [g for g in got if not isinstance(g, Exception)]
        assert len(winners) == 1
        assert all(isinstance(g, OfferLost | TaskBusy) for g in got if isinstance(g, Exception))
        if isinstance(got[0], Exception):
            continue
        await tasks.release(room="main", task_id=f"t{n}", agent="claude",
                        fencing_token=got[0].fencing_token, status="done",
                        instance=handle)


async def test_capacity_is_spent_atomically(pg_db):
    from vera_shared.office.ports.executor import NotAllowed

    handle = await ready_executor(max_parallel=1)
    await set_policy(pg_db, ["claude"])
    await open_task(pg_db, "a")
    await open_task(pg_db, "b")
    offers = [await offered(pg_db, "a"), await offered(pg_db, "b")]
    got = await asyncio.gather(*(outcome(accept_offer(handle, o)) for o in offers))
    assert sum(not isinstance(g, Exception) for g in got) == 1
    assert sum(isinstance(g, NotAllowed) for g in got) == 1


async def test_turning_the_canary_off_blocks_accept_at_once(pg_db, monkeypatch):
    from vera_shared.office.ports.executor import OfferLost
    from vera_shared.office.registry import probing

    handle = await ready_executor()
    await set_policy(pg_db, ["claude"])
    await open_task(pg_db, "t1")
    offer = await offered(pg_db, "t1")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "")
    assert (await probing.office_wait("claude", handle))["offers"] == []
    with pytest.raises(OfferLost, match="canary off"):
        await accept_offer(handle, offer)


async def test_server_executor_grant_and_access_are_rechecked(pg_db, monkeypatch):
    from vera_shared.office.dispatch.accept import office_accept
    from vera_shared.office.ports.executor import NotAllowed
    from vera_shared.office.routing.grants_service import set_project_grants

    server = "broker-claude"
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{server}:primary")
    handle = await ready_executor(server)
    await set_policy(pg_db, [server])
    await open_task(pg_db, "t1")
    offer = await offered(pg_db, "t1")
    with pytest.raises(NotAllowed):
        await office_accept(server, handle, offer.offer_id, offer.offer_epoch)
    await set_project_grants(room="main", project="Office", principals=["dot"],
                             changed_by="test", reason="допуск снят")
    with pytest.raises(NotAllowed, match="none_eligible"):
        await accept_offer(handle, offer, server)


async def test_expired_offer_is_lost_and_the_next_round_follows(pg_db):
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import live
    from vera_shared.office.ports.executor import OfferLost

    handle = await ready_executor()
    await set_policy(pg_db, ["claude"])
    await open_task(pg_db, "t1")
    offer = await offered(pg_db, "t1")
    async with pg_db() as s:
        row = await s.get(OfficeOfferRow, offer.offer_id)
        task = await s.get(RoomTaskRow, ("main", "t1"))
        task.created_at -= timedelta(seconds=10)
        row.expires_at = task.created_at + timedelta(seconds=5)
        await s.commit()
    with pytest.raises(OfferLost, match="expired"):
        await accept_offer(handle, offer)
    assert await live.offer_due(router(), "main", "t1") == 1
    async with pg_db() as s:
        states = (await s.execute(select(OfficeOfferRow.round, OfficeOfferRow.state)
                                  .order_by(OfficeOfferRow.round))).all()
        offers = (await s.execute(select(func.count()).select_from(OfficeOfferRow))).scalar_one()
    assert [tuple(r) for r in states] == [(1, "expired"), (3, "sent")] and offers == 2


async def test_grant_and_rule_writes_wait_for_an_accept_in_flight(pg_db):
    from vera_shared.office.routing.grants_service import set_project_grants
    from vera_shared.office.routing.policy_lock import hold_policy
    from vera_shared.office.routing.rules_service import set_routing_rule

    writes = (
        lambda: set_project_grants(room="main", project="Office", principals=["dot"],
                                   changed_by="test", reason="отзыв"),
        lambda: set_routing_rule(task_type="default", candidates=["primary"],
                                 changed_by="test", reason="смена"),
    )
    for write in writes:
        async with pg_db() as s:
            await hold_policy(s, exclusive=False)  # как office_accept до commit
            pending = asyncio.create_task(write())
            await asyncio.sleep(0.5)
            assert not pending.done()
            await s.commit()
        assert await asyncio.wait_for(pending, 5) >= 1


async def test_decline_and_accept_race_leaves_one_consistent_outcome(pg_db):
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch.accept import office_decline

    handle = await ready_executor()
    await set_policy(pg_db, ["claude"])
    for n in range(5):
        await open_task(pg_db, f"t{n}")
        offer = await offered(pg_db, f"t{n}")
        got = await asyncio.gather(
            outcome(accept_offer(handle, offer)),
            outcome(office_decline("claude", handle, offer.offer_id, offer.offer_epoch,
                                   "busy")))
        async with pg_db() as s:
            row = await s.get(OfficeOfferRow, offer.offer_id)
            task = await s.get(RoomTaskRow, ("main", f"t{n}"))
        accepted = not isinstance(got[0], Exception)
        assert accepted != (got[1] == "declined")
        assert row.state == ("accepted" if accepted else "declined")
        assert (task.lease_holder == "claude") == accepted
        if accepted:
            await tasks_release(f"t{n}", handle, got[0].fencing_token)


async def tasks_release(task_id: str, handle: str, fencing: int) -> None:
    from vera_shared.room import tasks

    await tasks.release(room="main", task_id=task_id, agent="claude", fencing_token=fencing,
                        status="done", instance=handle)


async def test_replay_checks_epoch_lease_and_current_fencing(pg_db):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.ports.executor import OfferLost
    from vera_shared.room import tasks
    from vera_shared.room.lease_instances import register_instance

    handle = await ready_executor(max_parallel=2)
    await set_policy(pg_db, ["claude"])
    await open_task(pg_db, "t1")
    offer = await offered(pg_db, "t1")
    await accept_offer(handle, offer)
    with pytest.raises(OfferLost):
        await accept_offer(handle, offer, epoch=offer.offer_epoch + 1)
    other = (await register_instance(principal="claude"))["instance"]
    await tasks.claim(room="main", task_id="t1", agent="claude", lease_seconds=600,
                      instance=other, takeover=True)
    with pytest.raises(OfferLost):
        await accept_offer(handle, offer)
    async with pg_db() as s:
        assert (await s.get(RoomTaskRow, ("main", "t1"))).holder_instance == other.split("~")[0]
