"""Возврат карточки по итогу CI на живом PostgreSQL: несколько сторожей, повтор и гонка с захватом."""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta

import pytest
import pytest_asyncio
from ci_wait_kit import CI, NEW, SHA, check_run, fake_github
from dashboard import ci_waits, pm_self_pickup
from dashboard.pm_self_pickup import free_ready_cards
from sqlalchemy import select
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import task_wait, tasks
from vera_shared.room.ci_wait import CiCheck, CiVerdict
from vera_shared.timeutil import utc_naive_now

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
WHO = {"room": "main", "agent": "claude"}
GREEN = CiVerdict(CiCheck(**CI, head_sha=SHA), "green", "success")


@pytest_asyncio.fixture
async def github(monkeypatch, pg_schema_reset):
    """Карточка ждёт проверку до завтра, аренда кончилась, проверка уже зелёная."""
    url = os.environ["TEST_DATABASE_URL"]
    monkeypatch.setenv("DATABASE_URL", url)
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    fake = fake_github(monkeypatch)
    await tasks.open_task(room="main", task_id="card-1", agent="dot", title="card", paths=None, project="muai",
                          auto_pickup=True, next_action="do", responsible="dot")
    await hold(1)
    fake.runs = [check_run()]
    yield fake
    await close_engine()


async def hold(token: int) -> None:
    await tasks.claim(task_id="card-1", lease_seconds=600, **WHO)
    await task_wait.wait(task_id="card-1", fencing_token=token, until_seconds=86_400, reason="жду тесты", ci=CI, **WHO)
    await lease(timedelta(seconds=-1))


async def lease(left: timedelta) -> None:
    async with get_session() as s:
        (await s.get(RoomTaskRow, ("main", "card-1"))).lease_until = utc_naive_now() + left


async def state() -> tuple[RoomTaskRow, list[str]]:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, ("main", "card-1"))
        data = await s.scalars(select(RoomTaskEventRow.data).where(
            RoomTaskEventRow.kind == "watchdog_action").order_by(RoomTaskEventRow.id))
        return row, [item["ci"]["outcome"] for item in data if item["action"] == "pm_requeue"]


async def test_workers_with_the_same_verdict_return_the_card_once(github):
    now = utc_naive_now()
    freed = await asyncio.gather(*(pm_self_pickup._free("main", "card-1", now, GREEN) for _ in range(4)))
    assert sorted(freed) == [False, False, False, True]
    assert await free_ready_cards(now + timedelta(hours=1)) == []
    row, outcomes = await state()
    assert (row.status, row.waiting_until, outcomes) == ("open", None, ["green"])


async def test_a_new_wait_after_the_return_ends_by_its_own_result(github):
    now = utc_naive_now()
    assert await free_ready_cards(now) == ["card-1"]
    await hold(2)
    github.head = NEW
    assert await free_ready_cards(now + timedelta(minutes=1)) == []
    assert await free_ready_cards(now + ci_waits.CHECK_EVERY) == ["card-1"]
    assert (await state())[1] == ["green", "stale"]


@pytest.mark.parametrize("change", ["lease", "claim", "new_sha"])
async def test_a_change_made_while_github_answers_wins(github, monkeypatch, change):
    ask = ci_waits.verdict

    async def slow(check):
        found = await ask(check)
        if change == "lease":
            await lease(timedelta(hours=1))
        elif change == "claim":
            await tasks.claim(room="main", task_id="card-1", agent="codex", lease_seconds=600)
        else:
            github.head = NEW
            await hold(2)
        return found

    monkeypatch.setattr(ci_waits, "verdict", slow)
    assert await free_ready_cards(utc_naive_now()) == []
    row, outcomes = await state()
    assert row.status == "in_progress" and row.lease_holder == ("codex" if change == "claim" else "claude")
    assert not outcomes and bool(row.waiting_until) == (change != "claim")


async def test_a_locked_card_is_left_and_returned_on_a_later_turn(github):
    now = utc_naive_now()
    async with get_session() as s:
        await s.get(RoomTaskRow, ("main", "card-1"), with_for_update=True)
        assert await asyncio.wait_for(free_ready_cards(now), 5) == []
    assert await free_ready_cards(now + ci_waits.CHECK_EVERY) == ["card-1"]
    assert (await state())[1] == ["green"]
