"""Порог остатка лимита действует на всех путях, где сервер сам отдаёт агенту новую работу."""
from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from office_pm_helpers import quota
from test_office_cloud_pickup import fire, later, ready  # noqa: F401
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.delivery import selection
from vera_shared.office import cloud_pickup
from vera_shared.office import cloud_pickup_repo as repo
from vera_shared.office.pick import reserve
from vera_shared.room import task_queue, tasks
from vera_shared.room.lease_instances import register_instance

pytestmark = pytest.mark.asyncio


async def _session(db, principal: str, used: int, name: str | None = None) -> dict:
    name = name or "Session " + uuid4().hex[:6]
    joined = await register_instance(
        principal=principal, label=name, session=name,
        client_info={"session": name, "executor_model": "claude-sonnet-5-5"})
    async with db() as s:
        s.add(quota(joined["instance_id"], principal, used=used))
    return {**joined, "name": name}


async def _next(who: dict):
    return await task_queue.next_task(
        room="main", agent="claude", project=None, session=who["name"], account=None,
        lease_seconds=600, instance=who["instance"])


@pytest.mark.parametrize("used,given", [(95, True), (96, False)])
async def test_queue_gives_no_new_card_below_the_reserve(sqlite_db, used, given):
    async with sqlite_db() as s:
        s.add(Task(room="main", task_id="q1", title="Очередь", created_by="claude",
                   status="open", auto_pickup=True))
    who = await _session(sqlite_db, "claude", used)
    assert bool(await _next(who)) is given
    if not given:
        await reserve.save(4, 0)  # порог один и меняется без перезапуска
        assert (await _next(who))["task_id"] == "q1"


@pytest.mark.parametrize("used,short", [(40, False), (97, True)])
async def test_pm_delivery_skips_a_name_without_quota(sqlite_db, used, short):
    await _session(sqlite_db, "dot", used, "Acer_Vera")
    async with sqlite_db() as s:
        assert await selection.name_short(s, "Acer_Vera", datetime.now(UTC).replace(tzinfo=None)) is short


async def _cloud_claim(who: dict, task_id: str):
    return await tasks.claim(room="main", task_id=task_id, agent="claude-cloud",
                             instance=who["instance"], lease_seconds=600)


async def test_refused_cloud_session_stops_further_launches_of_its_subscription(
        sqlite_db, monkeypatch, fire):  # noqa: F811
    await ready(sqlite_db, "first")
    await ready(sqlite_db, "second")
    await cloud_pickup.pickup_pass()
    low = await _session(sqlite_db, "claude-cloud", 97)
    with pytest.raises(tasks.TaskBusy, match="quota_reserve"):
        await _cloud_claim(low, "first")
    async with sqlite_db() as s:
        assert (await s.get(Item, (repo.KIND, "first"))).body["instance"] == low["instance_id"]
    later(monkeypatch, minutes=11)
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 1
    await reserve.save(2, 0)
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 2


async def test_running_cloud_session_keeps_its_card(sqlite_db, fire):  # noqa: F811
    from sqlalchemy import update
    from vera_shared.db.models_office_registry import OfficeExecutorRow

    await ready(sqlite_db, "first")
    await ready(sqlite_db, "second")
    await cloud_pickup.pickup_pass()
    who = await _session(sqlite_db, "claude-cloud", 40)
    await _cloud_claim(who, "first")
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorRow).values(
            limits=[{"window": "week", "percent_used": 99, "resets_at": "2999-01-01T00:00:00+00:00"}]))
    assert await _cloud_claim(who, "first")  # продление идущего прогона порог не трогает
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 1
