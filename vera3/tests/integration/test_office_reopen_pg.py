"""E4 на живом Postgres: возврат принятой задачи в open сдвигает эпоху ровно один раз даже
при параллельных проходах; старый офер в гонке с новым не даёт второй аренды."""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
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

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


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


async def _reopened(pg_db, *handles: str):
    """Принять офер эпохи 1 адресатом и вернуть задачу в open; второй экземпляр свободен."""
    from vera_shared.room import tasks

    await open_task(pg_db, "t1")
    old = await offered(pg_db, "t1")
    held = next(h for h in handles if h.split("~")[0] == old.executor_id)
    first = await accept_offer(held, old)
    await tasks.release(room="main", task_id="t1", agent="claude",
                        fencing_token=first.fencing_token, status="open", instance=held)
    return old, held, first, next(h for h in handles if h != held)


async def test_parallel_passes_after_reopen_advance_the_epoch_once(pg_db):
    from vera_shared.db.models_office_dispatch import OfficeTaskDispatchRow
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.office.dispatch import live

    handles = (await ready_executor(), await ready_executor())
    await set_policy(pg_db, ["claude"])
    await _reopened(pg_db, *handles)
    sent = await asyncio.gather(*(live.offer_due(router(), "main", "t1") for _ in range(4)))
    assert sum(sent) == 1
    async with pg_db() as s:
        epoch = (await s.get(OfficeTaskDispatchRow, ("main", "t1"))).offer_epoch
        offers = (await s.execute(select(OfficeOfferRow.offer_epoch, OfficeOfferRow.state)
                                  .order_by(OfficeOfferRow.sent_at))).all()
    assert epoch == 2
    assert [tuple(o) for o in offers] == [(1, "accepted"), (2, "sent")]


async def test_old_and_new_offer_race_gives_one_lease(pg_db):
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.office.dispatch import live
    from vera_shared.office.ports.executor import Accepted, OfferLost

    handles = (await ready_executor(), await ready_executor())
    await set_policy(pg_db, ["claude"])
    old, held, first, other = await _reopened(pg_db, *handles)
    assert await live.offer_due(router(), "main", "t1") == 1
    async with pg_db() as s:
        new = (await s.execute(select(OfficeOfferRow).where(
            OfficeOfferRow.offer_epoch == 2))).scalar_one()
    got = await asyncio.gather(outcome(accept_offer(held, old)),
                               outcome(accept_offer(other, new)))
    assert isinstance(got[0], OfferLost) and isinstance(got[1], Accepted)
    assert got[1].fencing_token == first.fencing_token + 1
    async with pg_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        claims = (await s.execute(select(RoomTaskEventRow.kind).where(
            RoomTaskEventRow.task_id == "t1", RoomTaskEventRow.kind == "claimed"))).all()
    assert (task.lease_holder, task.fencing_token) == ("claude", got[1].fencing_token)
    assert task.holder_instance == other.split("~")[0] and len(claims) == 2
    with pytest.raises(OfferLost):
        await accept_offer(held, old)
