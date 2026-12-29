"""Cloud launches leave the card free and never retry an uncertain web call."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from vera_shared import duet_wake
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import batch_quota, cloud_pickup
from vera_shared.office import cloud_pickup_repo as repo
from vera_shared.office.pm_owner_choice import CHOOSING
from vera_shared.room import tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def ready(db, task_id="cloud", **fields):
    async with db() as s:
        s.add(Task(room="main", task_id=task_id, project="muai", title="Исправить очередь",
                   created_by="office_dashboard", responsible="PM",
                   **{"auto_pickup": True} | fields))
        s.add(Item(kind="office_pm", id=task_id, body={
            "project": "muai", "access_required": [], "stage": CHOOSING,
            "goal": "Исправить выдачу и проверить", "work_estimate": {"hours": 1, "reason": "код и тесты"},
        }))


@pytest.fixture
def fire(monkeypatch):
    setting = duet_wake.WakeSetting(duet_wake.WakeTarget("claude-duet", "trig_TEST", "private"), "console")
    monkeypatch.setattr(duet_wake, "current_setting", AsyncMock(return_value=setting))
    call = AsyncMock(return_value=200)
    monkeypatch.setattr(duet_wake, "fire", call)
    return call


async def claim(task_id):
    joined = await register_instance(
        principal="claude", label="Cloud", session="Cloud",
        client_info={"session": "Cloud"})
    return await tasks.claim(room="main", task_id=task_id, agent="claude",
                             instance=joined["instance"], lease_seconds=600)


async def events(db):
    async with db() as s:
        return list(await s.scalars(select(Event).order_by(Event.id)))


async def test_mark_precedes_call_and_card_can_be_claimed(sqlite_db, monkeypatch, fire):
    await ready(sqlite_db)

    async def call(target, text):
        async with sqlite_db() as s:
            mark = await s.get(Item, (repo.KIND, "cloud"))
            assert mark.body["state"] == "reserved"
            card = await s.get(Task, ("main", "cloud"))
            assert card.status == "open" and card.lease_holder is None
        assert text == "cloud" and target.token == "private"
        await claim(text)
        return 200

    fire.side_effect = call
    await cloud_pickup.pickup_pass()
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 1
    with pytest.raises(tasks.TaskBusy):
        await tasks.claim(room="main", task_id="cloud", agent="codex", lease_seconds=600)


@pytest.mark.parametrize("reply,state", [(403, "refused"), (httpx.ReadTimeout("secret"), "unknown")])
async def test_failed_or_uncertain_launch_is_not_retried(sqlite_db, fire, reply, state):
    await ready(sqlite_db)
    if isinstance(reply, Exception):
        fire.side_effect = reply
    else:
        fire.return_value = reply
    await cloud_pickup.pickup_pass()
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 1
    written = await events(sqlite_db)
    assert written[-1].data["state"] == state
    assert "secret" not in str([e.text for e in written])


@pytest.mark.parametrize("fields", [
    {"personal": True}, {"auto_pickup": False}, {"status": "blocked"},
    {"waiting_until": utc_naive_now() + timedelta(hours=1)}, {"recovery_hold": True},
    {"depends_on": ["unfinished"]},
])
async def test_ineligible_cards_never_launch(sqlite_db, fire, fields):
    await ready(sqlite_db, **fields)
    await cloud_pickup.pickup_pass()
    fire.assert_not_awaited()


async def test_named_card_and_owner_pause_do_not_launch(sqlite_db, fire):
    await ready(sqlite_db, "named")
    await ready(sqlite_db, "paused")
    async with sqlite_db() as s:
        row = await s.get(Task, ("main", "named"))
        row.responsible = "specific-executor"
    await pause_by_owner(room="main", task_id="paused", reason="подождать")
    await cloud_pickup.pickup_pass()
    fire.assert_not_awaited()


async def test_free_server_defers_cloud_until_it_is_busy(sqlite_db, monkeypatch, fire):
    await ready(sqlite_db)
    free = AsyncMock(return_value=["li_server"])
    monkeypatch.setattr(repo, "free_brokers", free)
    await cloud_pickup.pickup_pass()
    fire.assert_not_awaited()
    free.return_value = []
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 1


@pytest.mark.parametrize("change", [{"stage": "Новые — подготовка"}, {"work_estimate": None}])
async def test_pm_brief_and_estimate_are_required(sqlite_db, fire, change):
    await ready(sqlite_db)
    async with sqlite_db() as s:
        pm = await s.get(Item, ("office_pm", "cloud"))
        pm.body = {**pm.body, **change}
    await cloud_pickup.pickup_pass()
    fire.assert_not_awaited()


async def test_no_cloud_setting_does_not_consume_attempt(sqlite_db, monkeypatch, fire):
    await ready(sqlite_db)
    monkeypatch.setattr(duet_wake, "current_setting", AsyncMock(return_value=None))
    await cloud_pickup.pickup_pass()
    async with sqlite_db() as s:
        assert await s.get(Item, (repo.KIND, "cloud")) is None
    fire.assert_not_awaited()


async def test_timeout_once_after_restart_and_no_false_timeout_after_claim(sqlite_db, monkeypatch, fire):
    await ready(sqlite_db, "waiting")
    await ready(sqlite_db, "taken")
    await cloud_pickup.pickup_pass()
    await claim("taken")
    monkeypatch.setattr(repo, "utc_naive_now", lambda: utc_naive_now() + timedelta(minutes=11))
    await cloud_pickup.pickup_pass()
    await cloud_pickup.pickup_pass()
    missed = [e for e in await events(sqlite_db) if (e.data or {}).get("state") == "not_claimed"]
    assert [e.task_id for e in missed] == ["waiting"]
    assert "вызов принят, но сессия карточку не взяла" in missed[0].text and "accepted" not in missed[0].text
    async with sqlite_db() as s:
        card = await s.get(Task, ("main", "waiting"))
        assert card.status == "open" and card.auto_pickup
    assert fire.await_count == 2


async def test_live_server_free_projects_control_launch(sqlite_db, fire):
    from vera_shared.db.models_office_registry import OfficeExecutorRow

    await ready(sqlite_db)
    joined = await register_instance(principal="broker-codex", label="Server")
    async with sqlite_db() as s:
        s.add(OfficeExecutorRow(
            executor_id=joined["instance_id"], principal="broker-codex", runtime="broker",
            machine="server", status="ready", projects_available=["muai"],
            ready_until=utc_naive_now() + timedelta(minutes=3)))
    await cloud_pickup.pickup_pass()
    fire.assert_not_awaited()
    async with sqlite_db() as s:
        server = await s.get(OfficeExecutorRow, joined["instance_id"])
        server.projects_available = []
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 1


async def test_a_free_server_without_its_subscription_does_not_hold_the_card(sqlite_db, monkeypatch, fire):
    await ready(sqlite_db)
    monkeypatch.setattr(repo, "free_brokers", AsyncMock(return_value=["li_server"]))
    monkeypatch.setattr(batch_quota, "batch_mode", lambda: "on")
    monkeypatch.setattr(batch_quota, "stops", AsyncMock(return_value=True))
    monkeypatch.setattr(batch_quota, "cards_left", AsyncMock(return_value=batch_quota.Left(1, "reserve")))
    await cloud_pickup.pickup_pass()
    fire.assert_not_awaited()
    batch_quota.cards_left.return_value = batch_quota.UNKNOWN
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 1


async def test_reserved_mark_survives_crash_before_http(sqlite_db, fire):
    await ready(sqlite_db)
    assert await repo.reserve("main", "cloud")
    await cloud_pickup.pickup_pass()
    fire.assert_not_awaited()
