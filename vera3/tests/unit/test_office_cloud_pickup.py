"""Cloud launches leave the card free and never retry an uncertain web call."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import cloud_launchers, cloud_pickup
from vera_shared.office import cloud_pickup_repo as repo
from vera_shared.office.cloud_launchers import Launcher, Reply
from vera_shared.office.cloud_marks import cloud_first, launch_late
from vera_shared.office.pm_owner_choice import CHOOSING
from vera_shared.room import task_take, tasks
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
    monkeypatch.setattr(cloud_launchers, "load", AsyncMock(
        return_value=[Launcher("Claude", "claude", "trig_TEST", "private")]))
    call = AsyncMock(return_value=Reply(200, "session_01"))
    monkeypatch.setattr(cloud_launchers, "fire", call)
    return call


def later(monkeypatch, **delta):
    """Часы запуска и ворот аренды уходят вперёд вместе."""
    for module in (repo, task_take):
        monkeypatch.setattr(module, "utc_naive_now", lambda: utc_naive_now() + timedelta(**delta))


async def claim(task_id, agent="claude"):
    name = "Cloud " + uuid4().hex[:6]
    joined = await register_instance(
        principal=agent, label=name, session=name,
        client_info={"session": name})
    return await tasks.claim(room="main", task_id=task_id, agent=agent,
                             instance=joined["instance"], lease_seconds=600)


async def events(db):
    async with db() as s:
        return list(await s.scalars(select(Event).order_by(Event.id)))


@pytest.mark.parametrize("personal", [False, True])
async def test_mark_precedes_call_and_card_can_be_claimed(sqlite_db, monkeypatch, fire, personal):
    await ready(sqlite_db, personal=personal)

    async def call(target, text):
        async with sqlite_db() as s:
            mark = await s.get(Item, (repo.KIND, "cloud"))
            assert mark.body["state"] == "reserved"
            card = await s.get(Task, ("main", "cloud"))
            assert card.status == "open" and card.lease_holder is None
        assert text == "cloud" and target.token == "private"
        await claim(text, "claude-cloud")
        return Reply(200, "session_01")

    fire.side_effect = call
    await cloud_pickup.pickup_pass()
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 1
    with pytest.raises(tasks.TaskBusy):
        await tasks.claim(room="main", task_id="cloud", agent="codex", lease_seconds=600)


@pytest.mark.parametrize("reply,state", [(Reply(403), "refused"), (httpx.ReadTimeout("secret"), "unknown")])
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
    {"auto_pickup": False}, {"status": "blocked"},
    {"waiting_until": utc_naive_now() + timedelta(hours=1)},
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
    await cloud_pickup.pickup_pass()
    fire.assert_not_awaited()
    told = [e.text for e in await events(sqlite_db) if (e.data or {}).get("state") == "no_estimate"]
    assert told == (["Облако карточку не берёт: PM не записал оценку работы."] if "work_estimate" in change else [])


@pytest.mark.parametrize("slots", ["0", "1"])
@pytest.mark.parametrize("estimated", [True, False])
async def test_the_server_route_does_not_need_the_estimate(sqlite_db, monkeypatch, fire, slots, estimated):
    monkeypatch.setenv("OFFICE_CLOUD_SLOTS", slots)
    await ready(sqlite_db)
    async with sqlite_db() as s:
        pm = await s.get(Item, ("office_pm", "cloud"))
        pm.body = {**pm.body, **({} if estimated else {"work_estimate": None})}
    await cloud_pickup.pickup_pass()
    assert fire.await_count == int(estimated)
    async with sqlite_db() as s:
        task = await s.get(Task, ("main", "cloud"))
        held = await cloud_first(s, task, utc_naive_now() + timedelta(minutes=1))
    assert held is (slots == "1" and estimated)  # without a launch the server waits 30 seconds only


async def test_no_cloud_setting_does_not_consume_attempt(sqlite_db, monkeypatch, fire):
    await ready(sqlite_db)
    monkeypatch.setattr(cloud_launchers, "load", AsyncMock(return_value=[]))
    await cloud_pickup.pickup_pass()
    async with sqlite_db() as s:
        assert await s.get(Item, (repo.KIND, "cloud")) is None
    fire.assert_not_awaited()


async def test_second_card_waits_until_the_first_is_taken(sqlite_db, fire):
    await ready(sqlite_db, "first")
    await ready(sqlite_db, "second")
    await cloud_pickup.pickup_pass()
    await cloud_pickup.pickup_pass()
    assert [call.args[1] for call in fire.await_args_list] == ["first"]
    assert await repo.reserve("main", "second", ["Claude"]) is None
    await claim("first", "claude-cloud")
    await cloud_pickup.pickup_pass()
    assert [call.args[1] for call in fire.await_args_list] == ["first", "second"]


async def test_session_number_is_kept_and_subscriptions_take_turns(sqlite_db, monkeypatch, fire):
    monkeypatch.setattr(cloud_launchers, "load", AsyncMock(return_value=[
        Launcher(name, "claude", "trig_TEST", "private") for name in ("Claude", "Claude 2")]))
    used = []
    for task_id in ("one", "two", "three"):
        await ready(sqlite_db, task_id)
        await cloud_pickup.pickup_pass()
        await claim(task_id, "claude-cloud")
        used.append(fire.await_args.args[0].name)
    assert used == ["Claude", "Claude 2", "Claude"]
    async with sqlite_db() as s:
        assert (await s.get(Item, (repo.KIND, "two"))).body["session"] == "session_01"
    accepted = [e for e in await events(sqlite_db) if (e.data or {}).get("state") == "accepted"]
    assert all("https://claude.ai/code/session_01" in e.text for e in accepted) and len(accepted) == 3


async def test_ten_minutes_reported_once_then_next_card_starts(sqlite_db, monkeypatch, fire):
    await ready(sqlite_db, "waiting")
    await ready(sqlite_db, "z-next")
    await cloud_pickup.pickup_pass()
    later(monkeypatch, minutes=9)
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 1
    later(monkeypatch, minutes=11)
    await cloud_pickup.pickup_pass()
    await cloud_pickup.pickup_pass()
    missed = [e for e in await events(sqlite_db) if (e.data or {}).get("state") == "not_claimed"]
    assert [e.task_id for e in missed] == ["waiting"]
    assert "вызов принят, но сессия карточку не взяла" in missed[0].text and "accepted" not in missed[0].text
    async with sqlite_db() as s:
        card = await s.get(Task, ("main", "waiting"))
        assert card.status == "open" and card.auto_pickup
    assert [call.args[1] for call in fire.await_args_list] == ["waiting", "z-next"]


async def test_no_report_when_the_card_was_taken(sqlite_db, monkeypatch, fire):
    await ready(sqlite_db)
    await cloud_pickup.pickup_pass()
    await claim("cloud")
    later(monkeypatch, minutes=11)
    await cloud_pickup.pickup_pass()
    assert not [e for e in await events(sqlite_db) if (e.data or {}).get("state") == "not_claimed"]


async def test_late_cloud_session_is_refused_and_others_are_not(sqlite_db, monkeypatch, fire):
    await ready(sqlite_db)
    await cloud_pickup.pickup_pass()
    later(monkeypatch, minutes=11)
    with pytest.raises(tasks.TaskBusy, match="cloud_launch_late"):
        await claim("cloud", "claude-cloud")
    assert await claim("cloud", "claude")


async def test_cloud_session_that_came_in_time_may_return_to_its_card(sqlite_db, fire):
    await ready(sqlite_db)
    await cloud_pickup.pickup_pass()
    await claim("cloud", "claude-cloud")
    async with sqlite_db() as s:
        assert not await launch_late(s, "main", "cloud", utc_naive_now() + timedelta(minutes=30))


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
    await cloud_pickup.pickup_pass()
    fire.assert_not_awaited()


async def test_reserved_mark_survives_crash_before_http(sqlite_db, fire):
    await ready(sqlite_db)
    assert await repo.reserve("main", "cloud", ["Claude"])
    await cloud_pickup.pickup_pass()
    fire.assert_not_awaited()


async def test_cloud_first_fills_its_slots_and_holds_the_cards_from_the_server(sqlite_db, monkeypatch, fire):
    monkeypatch.setenv("OFFICE_CLOUD_SLOTS", "2")
    monkeypatch.setattr(repo, "free_brokers", AsyncMock(return_value=["li_server"]))
    for task_id in ("a", "b", "c"):
        await ready(sqlite_db, task_id)

    async def server_may_take(task_id, **delta):
        async with sqlite_db() as s:
            return not await cloud_first(s, await s.get(Task, ("main", task_id)),
                                         utc_naive_now() + timedelta(**delta))

    assert not await server_may_take("a")
    for _ in range(3):
        await cloud_pickup.pickup_pass()
    assert [call.args[1] for call in fire.await_args_list] == ["a", "b"]
    assert not await server_may_take("a", minutes=9)
    assert await server_may_take("a", minutes=11)
    assert await server_may_take("c", minutes=1)
    await claim("a", "claude-cloud")
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 2


async def test_cloud_first_returns_a_refused_card(sqlite_db, monkeypatch, fire):
    monkeypatch.setenv("OFFICE_CLOUD_SLOTS", "3")
    fire.return_value = Reply(429)
    await ready(sqlite_db, "one")
    await ready(sqlite_db, "two")
    await cloud_pickup.pickup_pass()
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 1
    async with sqlite_db() as s:
        assert not await cloud_first(s, await s.get(Task, ("main", "one")), utc_naive_now())


@pytest.mark.parametrize(("launchers", "models", "chosen"), [
    (["Claude Sonnet", "Claude Opus"], ["astra", "opus"], "Claude Opus"),
    (["Claude Opus", "Claude Sonnet"], ["sonnet", "sol"], "Claude Sonnet"),
    (["Claude Opus"], ["sonnet", "sol"], "Claude Opus"),
    (["Claude Sonnet"], ["astra", "opus"], None),
    (["Claude"], ["astra", "opus"], "Claude"),
])
async def test_card_goes_to_the_launch_with_the_model_the_pm_named(sqlite_db, launchers, models, chosen):
    await ready(sqlite_db, "card")
    async with sqlite_db() as s:
        pm = await s.get(Item, ("office_pm", "card"))
        pm.body = {**pm.body, "models": models}
    assert await repo.reserve("main", "card", launchers) == chosen


async def test_codex_shares_the_mark_the_window_and_the_return_to_the_server(sqlite_db, monkeypatch, fire):
    monkeypatch.setattr(cloud_launchers, "load", AsyncMock(
        return_value=[Launcher("Codex Astra", "codex", "aib.zapleo.com", "private")]))
    fire.return_value = Reply(200, "0199f3a1-1111")
    await ready(sqlite_db)
    await cloud_pickup.pickup_pass()
    await cloud_pickup.pickup_pass()
    later(monkeypatch, minutes=11)
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 1                     # та же карточка второй раз не запускается
    written = await events(sqlite_db)
    assert [e.data["state"] for e in written if e.data and "state" in e.data] == ["reserved", "accepted", "not_claimed"]
    assert "Сессия: 0199f3a1-1111" in next(e.text for e in written if (e.data or {}).get("state") == "accepted")
    with pytest.raises(tasks.TaskBusy, match="cloud_launch_late"):
        await claim("cloud", "codex-cloud")
    assert await claim("cloud")


async def test_a_working_codex_session_takes_a_cloud_slot(sqlite_db, monkeypatch, fire):
    monkeypatch.setenv("OFFICE_CLOUD_SLOTS", "1")
    await ready(sqlite_db, "one")
    await ready(sqlite_db, "two")
    await cloud_pickup.pickup_pass()
    await claim("one", "codex-cloud")
    await cloud_pickup.pickup_pass()
    assert fire.await_count == 1
