"""Возврат ожидающей карточки на живом PostgreSQL: два сторожа сразу, повтор и гонка с захватом и паузой."""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta

import pytest
import pytest_asyncio
from dashboard.pm_self_pickup import free_ready_cards
from sqlalchemy import select
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import owner_actions, task_wait, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
WHO = {"room": "main", "agent": "claude", "fencing_token": 1}


@pytest_asyncio.fixture
async def waiting(monkeypatch, pg_schema_reset):
    """Карточка ждёт уже законченную зависимость до завтра, аренда кончилась."""
    url = os.environ["TEST_DATABASE_URL"]
    monkeypatch.setenv("DATABASE_URL", url)
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    for key, deps in (("dep-1", []), ("card-1", ["dep-1"])):
        await tasks.open_task(room="main", task_id=key, agent="dot", title=key, paths=None, project="muai",
                              auto_pickup=True, next_action="do", responsible="dot", depends_on=deps)
        await tasks.claim(room="main", task_id=key, agent="claude", lease_seconds=600)
    await task_wait.wait(task_id="card-1", until_seconds=86_400, reason="depends_on=dep-1", **WHO)
    await tasks.release(task_id="dep-1", status="done", **WHO)
    async with get_session() as s:
        (await s.get(RoomTaskRow, ("main", "card-1"))).lease_until = utc_naive_now() - timedelta(seconds=1)
    yield
    await close_engine()


async def state() -> tuple[RoomTaskRow, int]:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, ("main", "card-1"))
        data = await s.scalars(select(RoomTaskEventRow.data).where(RoomTaskEventRow.kind == "watchdog_action"))
        return row, sum(item["action"] == "pm_requeue" for item in data)


async def test_two_workers_and_a_repeat_return_the_card_once(waiting):
    now = utc_naive_now()
    freed = await asyncio.gather(*(free_ready_cards(now) for _ in range(4)))
    assert sorted(freed) == [[], [], [], ["card-1"]]
    assert await free_ready_cards(now) == []
    row, returns = await state()
    assert (row.status, row.waiting_until, returns) == ("open", None, 1)


@pytest.mark.parametrize("change", ["lease", "pause"])
async def test_a_change_made_while_the_worker_looks_wins(waiting, monkeypatch, change):
    """Список уже прочитан, а карточку до блокировки продлили или поставили на паузу."""
    from dashboard import pm_self_pickup

    free = pm_self_pickup._free

    async def late(room, key, now):
        if change == "pause":
            await owner_actions.pause_by_owner(room=room, task_id=key, reason="r")
        else:
            async with get_session() as s:
                (await s.get(RoomTaskRow, (room, key))).lease_until = now + timedelta(hours=1)
        return await free(room, key, now)

    monkeypatch.setattr(pm_self_pickup, "_free", late)
    assert await free_ready_cards(utc_naive_now()) == []
    row, returns = await state()
    assert row.status == "in_progress" and row.waiting_until and not returns


async def test_a_card_locked_by_a_claim_is_left_to_it(waiting):
    async with get_session() as s:
        row = await s.get(RoomTaskRow, ("main", "card-1"), with_for_update=True)
        assert await asyncio.wait_for(free_ready_cards(utc_naive_now()), 5) == []
        row.lease_until = utc_naive_now() + timedelta(hours=1)
    assert await free_ready_cards(utc_naive_now()) == []
    assert (await state())[1] == 0
