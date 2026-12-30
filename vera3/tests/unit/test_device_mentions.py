"""A named device decides who may take the work. An unclear mention only closes the common pool."""
from datetime import timedelta
from time import perf_counter

import pytest
from dashboard.console import office_pm
from dashboard.console.studio_team import state as st
from office_pm_helpers import listening, pm_turn, quota, subscription
from sqlalchemy import select
from test_device_delivery import _setup
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from test_open_pool import _grant, _join
from test_pool_rules import _claim, _step
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import delivery, delivery_issue
from vera_shared.office import common_pool, device_route, task_intake
from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.owner_task import owner_acts
from vera_shared.office.pm_owner_choice import PM_WAITING_ASSIGNEE
from vera_shared.room import handoff, task_queue, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now


@pytest.mark.parametrize(("text", "names"), [
    ("Проверить, выключен ли звук на Acer", {"acer"}), ("Проверь камеру на моём Асусе", {"asus"}),
    ("Проверь на Эйсере звук", {"acer"}), ("На ноутбуке Асус проверить звук", {"asus"}),
    ("Проверить на Acer-ноутбуке звук", {"acer"}), ("Не работает звук на Acer", {"acer"}),
    ("Проверить на Acer и на Asus", {"acer", "asus"}), ("device=lab-1", {"lab-1"}),
])
def test_place_of_work_is_recognised(text, names):
    assert device_route._scan((text,)) == (names, True)


@pytest.mark.parametrize("text", [
    "Собрать отзывы на Acer", "Узнать цену на Asus", "Перенести файлы с Acer на Asus", "Скопировать папку на Acer",
    "Запускать не на Acer", "Сделать как на Acer", "У моего Acer нет звука", "Проверить на Acer и Asus",
    "На Acer работает, на сервере нет", "Цена на Asus. Проверить звук на Acer", "Собрал на Acer, дальше PR",
    "Проверено на Acer, осталось выпустить", "Узнать цену на Acer Aspire",
])
def test_unclear_mention_binds_nothing_and_closes_the_pool(text):
    assert device_route._scan((text,)) == (set(), True)


@pytest.mark.parametrize("text", [
    None, "", "Поле формы", "Дополнить отчёт про Acer", "Статья о ноутбуке Acer", "Передать Acer_Vera",
    "Ответ для Acer-Vera", "Открыть acer.com", "Уточнить на ПК Windows", "Acer: нет звука", "[Acer] Поправить форму",
    "Проверить звук Acer", "Лежит в D:/acer/logs", r"Файл C:\Users\acer\a.txt", "Спросить у Acer Office",
    "Написать на Acer Vera", "Acer Office не отвечает",
])
def test_label_path_or_session_name_changes_nothing(text):
    assert not device_route.mentioned(text)


@pytest.mark.parametrize("text", ["на Acer " * 1250, "Acer, " * 1700, "Проверено на Acer и " * 500])
def test_long_text_is_checked_quickly(text):
    started = perf_counter()
    device_route.mentioned(text)
    assert perf_counter() - started < 1

@pytest.mark.asyncio
@pytest.mark.parametrize(("device", "expected"), [
    ("Acer", ("Local", "sent")), ("Asus", (SERVER_DISPATCHER, "waiting_executor"))])
async def test_short_form_uses_the_device_route(sqlite_db, monkeypatch, device, expected):
    key, *_, now = await _setup(sqlite_db, monkeypatch, "Acer")
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        row.next_action = f"Проверить, выключен ли звук на {device}"
        assert await device_route.requested_machine(db, row) == device.casefold()
        ticket = Item(kind=jobs.DELIVERY, id="short", body={"at": now.isoformat()})
        await delivery._advance(db, ticket, row, now, server_dispatcher=True)
        assert (row.responsible, ticket.body["state"]) == expected


async def _offer(sqlite_db, text, project="Vera"):
    row = task("work", next_action=text)
    row.project, row.responsible = project, SERVER_DISPATCHER
    now = utc_naive_now()
    await add(sqlite_db, row, Item(kind=jobs.DELIVERY, id="work", body={
        "id": "work", "room": "main", "task": "work", "state": "queued", "at": jobs.stamp(now)}))
    result = await _step(sqlite_db, now)
    async with sqlite_db() as db:
        return *result, (await db.get(Item, (jobs.DELIVERY, "work"))).body.get("reason") or ""


@pytest.mark.asyncio
@pytest.mark.parametrize("project", ["Vera", "Office", "academy", "SIM", "Veranda"])
@pytest.mark.parametrize("text", ["Проверить звук на Acer", "У Acer нет звука"])
async def test_pool_is_not_offered_a_device_card(sqlite_db, monkeypatch, project, text):
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")  # the hand-out under test does not touch self-pickup projects
    await _join(sqlite_db, "claude", "Fresh")
    target, state, reason = await _offer(sqlite_db, text, project)
    assert (target, state) == (SERVER_DISPATCHER, "waiting_executor") and common_pool.DEVICE in reason


@pytest.mark.asyncio
async def test_mere_mention_still_reaches_the_pool(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    assert await _offer(sqlite_db, "Acer: нет звука") == ("Fresh", "sent", "")


@pytest.mark.asyncio
async def test_device_added_after_the_offer_closes_it(sqlite_db):
    joined = await _join(sqlite_db, "claude", "Fresh")
    assert (await _offer(sqlite_db, "Проверить звук"))[0] == "Fresh"
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "work"))).next_action = "Проверить звук на Acer"
    assert await _next(joined, "claude", "Fresh") is None
    later = utc_naive_now() + timedelta(seconds=5)
    assert await _step(sqlite_db, later) == (SERVER_DISPATCHER, "waiting_executor")


async def _intake(sqlite_db, monkeypatch, body):
    """A real request through the Office intake, with its origin record."""
    monkeypatch.setenv("OFFICE_ROOM", "main")
    monkeypatch.setenv("OFFICE_AUTO_PICKUP", "1")
    made = await task_intake.submit(
        OfficePrincipal("dot", "Vera"), key="device", title="Проверка", body=body,
        origin={"channel": "chatgpt"}, result_recipient={"channel": "chatgpt"})
    return made["task_id"]


async def _deliver(sqlite_db, key):
    async with sqlite_db() as db:
        row, now = await db.get(RoomTaskRow, ("main", key)), utc_naive_now()
        ticket = Item(kind=jobs.DELIVERY, id="intake", body={"at": jobs.stamp(now)})
        await delivery._advance(db, ticket, row, now, server_dispatcher=True)
        return row.responsible, ticket.body["state"], ticket.body.get("reason") or ""


async def _next(joined, principal, session):
    return await task_queue.next_task(room="main", agent=principal, project=None, session=session, account=None,
                                      instance=joined["instance"], lease_seconds=120)


async def _own(sqlite_db, computer="Acer"):
    """The project's own session. Its passport names the computer."""
    joined = await _join(sqlite_db, "dot", "Acer_Vera")
    await add(sqlite_db, Reg(executor_id=joined["instance_id"], principal="dot", epoch=joined["epoch"],
                             runtime="Room MCP", machine="", hardware={"name": computer} if computer else None,
                             limits=[{"percent_used": 40}]))  # a PM card needs a reported quota
    return joined


BODIES = ["Проверь звук на Acer.", "Проверь звук на ноутбуке Acer.", "Проверь звук на Acer или на Asus."]


@pytest.mark.asyncio
@pytest.mark.parametrize("computer", ["Acer", "Asus", None])
async def test_intake_for_two_devices_is_not_handed_to_a_session_of_one(sqlite_db, monkeypatch, computer):
    own = await _own(sqlite_db, computer)
    key = await _intake(sqlite_db, monkeypatch, "Сравни звук на Acer и на Asus.")
    target, state, reason = await _deliver(sqlite_db, key)
    assert (target, state) == (SERVER_DISPATCHER, "waiting_executor")
    assert "устройства acer и asus" in reason and "разделите карточку" in reason
    assert await _next(own, "dot", "Acer_Vera") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("body", BODIES)
async def test_intake_without_a_grant_goes_to_the_projects_own_session(sqlite_db, monkeypatch, body):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    own = await _own(sqlite_db)
    key = await _intake(sqlite_db, monkeypatch, body)
    assert await _deliver(sqlite_db, key) == ("Acer_Vera", "sent", "")
    assert await _next(fresh, "claude", "Fresh") is None
    assert (await _claim(own, key, "dot", "Acer_Vera"))["lease_holder"] == "dot"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", BODIES)
async def test_own_session_without_a_confirmed_computer_waits(sqlite_db, monkeypatch, body):
    own = await _own(sqlite_db, None)
    key = await _intake(sqlite_db, monkeypatch, body)
    target, state, reason = await _deliver(sqlite_db, key)
    assert (target, state) == (SERVER_DISPATCHER, "waiting_executor") and "устройство acer" in reason
    assert await _next(own, "dot", "Acer_Vera") is None
    assert "устройство acer" in (await _claim(own, key, "dot", "Acer_Vera"))["warning"]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", BODIES)
async def test_pool_session_is_never_handed_a_device_request(sqlite_db, monkeypatch, body):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    key = await _intake(sqlite_db, monkeypatch, body)
    assert await _next(fresh, "claude", "Fresh") is None
    target, state, reason = await _deliver(sqlite_db, key)
    assert (target, state) == (SERVER_DISPATCHER, "waiting_executor") and common_pool.DEVICE in reason
    assert await _next(fresh, "claude", "Fresh") is None
    async with sqlite_db() as db:
        inst = fresh["instance_id"]
        assert await common_pool.screen(db, await db.get(RoomTaskRow, ("main", key)), (inst,), utc_naive_now()) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["consent", "listener"])
async def test_session_that_never_joined_the_pool_takes_it_only_by_number(sqlite_db, monkeypatch, missing):
    fresh = await _join(sqlite_db, "claude", "Fresh", missing=missing)
    key = await _intake(sqlite_db, monkeypatch, BODIES[0])
    assert await _next(fresh, "claude", "Fresh") is None
    assert (await _claim(fresh, key))["lease_holder"] == "claude"


async def _name_device(sqlite_db, key):
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        row.title = "Проверка звука на Acer"
        for event in await db.scalars(select(RoomTaskEventRow).where(
                RoomTaskEventRow.task_id == key, RoomTaskEventRow.kind == "created")):
            event.text = row.title
        await db.commit()
        assert await common_pool.card_closed(db, row)


@pytest.mark.asyncio
@pytest.mark.parametrize("session", ["Fresh", None])
async def test_holder_keeps_a_live_lease_after_reconnecting(sqlite_db, monkeypatch, session):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    key = await _intake(sqlite_db, monkeypatch, "Проверь звук.")
    assert (await _claim(fresh, key, session=session))["lease_holder"] == "claude"
    await _name_device(sqlite_db, key)
    again = await register_instance(principal="claude", label="Fresh", session="Fresh", resume=fresh["instance"])
    assert (await _claim(again, key))["lease_holder"] == "claude"
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        assert await common_pool.device_refuses(db, row, "claude", "Other", None, utc_naive_now())
        assert await common_pool.device_refuses(db, row, "claude", "Fresh", None, row.lease_until)


@pytest.mark.asyncio
@pytest.mark.parametrize("by_owner", [True, False])
async def test_handoff_of_a_device_card_needs_the_owner(sqlite_db, monkeypatch, by_owner):
    own = await _join(sqlite_db, "dot", "Acer_Vera")
    fresh = await _join(sqlite_db, "claude", "Fresh")
    key = await _intake(sqlite_db, monkeypatch, BODIES[0])
    held = await _claim(own, key, "dot", "Acer_Vera")
    await handoff.offer(room="main", task_id=key, agent="dot", fencing_token=held["fencing_token"],
                        to_agent="claude", instance=own["instance"],
                        owner_check=(lambda row: None) if by_owner else None)
    accept = {"room": "main", "task_id": key, "agent": "claude", "session": "Fresh", "instance": fresh["instance"]}
    if by_owner:
        assert (await handoff.accept(**accept))["lease_holder"] == "claude"
        return
    with pytest.raises(handoff.HandoffError, match="устройство"):
        await handoff.accept(**accept)


@pytest.mark.asyncio
async def test_intake_with_a_grant_but_no_workspace_follows_the_grant(sqlite_db, monkeypatch):
    own = await _own(sqlite_db)
    await add(sqlite_db, _grant("muai", "dot"))
    key = await _intake(sqlite_db, monkeypatch, BODIES[0])
    assert (await _deliver(sqlite_db, key))[:2] == ("Acer_Vera", "sent")
    assert (await _claim(own, key, "dot", "Acer_Vera"))["lease_holder"] == "dot"


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "note", "open_to_pool"), [
    ("Проверь звук.", "Продолжить на Acer", True), ("Проверь звук на Acer.", "Выпустить PR", False)])
async def test_notes_of_an_executor_do_not_choose_the_device(sqlite_db, monkeypatch, body, note, open_to_pool):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    own = await _join(sqlite_db, "dot", "Acer_Vera")
    key = await _intake(sqlite_db, monkeypatch, body)
    held = await _claim(own, key, "dot", "Acer_Vera")
    mine = {"room": "main", "task_id": key, "agent": "dot", "fencing_token": held["fencing_token"],
            "instance": own["instance"]}
    for text in (note, note + " сегодня"):
        await tasks.update(**mine, note="Шаг", next_action=text)
    await tasks.release(**mine, status="open")
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        assert await device_route.owner_text(db, row) == ("Проверка", body)
        assert await common_pool.card_closed(db, row) is not open_to_pool
    assert bool(await _next(fresh, "claude", "Fresh")) is open_to_pool


@pytest.mark.asyncio
async def test_correction_of_the_card_counts_after_a_lease(sqlite_db, monkeypatch):
    key = await _intake(sqlite_db, monkeypatch, "Проверь звук.")
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        row.fencing_token, row.next_action = 1, "Проверь звук на Acer."
        await record_event(db, room="main", task_id=key, kind="metadata_updated", agent="dot",
                           data={"before": {"next_action": "Проверь звук."},
                                 "after": {"next_action": "Проверь звук на Acer."}})
        await db.flush()
        assert (await device_route.owner_text(db, row))[1] == "Проверь звук на Acer."


@pytest.mark.asyncio
async def test_lease_taken_before_the_binding_is_accepted(sqlite_db, monkeypatch):
    key, *_ = await _setup(sqlite_db, monkeypatch, "Acer")
    now = utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        row.lease_holder, row.holder_session, row.responsible = "dot", "Acer_Vera", "Acer_Vera"
        row.fencing_token, row.status, row.lease_until = 1, "in_progress", now + timedelta(minutes=5)
        assert await device_route.requested_machine(db, row) == "acer"
        ticket = Item(kind=jobs.DELIVERY, id="old", body={"at": jobs.stamp(now)})
        await delivery._advance(db, ticket, row, now, server_dispatcher=True)
        assert ticket.body["state"] == "accepted"


async def _publish(sqlite_db, **text):
    row = {"id": "studio-1", "project": "Vera", "title": "Поле", "goal": "Поле", "event_id": None, "priority": 2,
           "trusted": False, "state": "queued", "attempts": 0, "sources": ["studio-1"],
           "brief": "Проверить звук", "models": ["sonnet"], "qa_required": False,
           "work_estimate": {"hours": 1, "reason": "Проверка звука"}, **text}
    await add(sqlite_db, Item(kind=office_pm.KIND, id="studio-1", body=row),
              Item(kind=jobs.DELIVERY, id="studio-1", body={
                  "room": "main", "task": "studio-1", "state": "queued", "at": jobs.stamp(utc_naive_now())}))
    async with st.atomic(), st._use() as db:
        await office_pm.issue(db, row)


@pytest.mark.asyncio
async def test_brief_of_the_model_does_not_choose_the_device(sqlite_db):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    await add(sqlite_db, quota(fresh["instance_id"], "claude", epoch=fresh["epoch"]))
    await _publish(sqlite_db, brief="Проверить звук на Acer")
    assert (await _claim(fresh, "studio-1"))["lease_holder"] == "claude"


@pytest.mark.asyncio
async def test_pm_card_with_a_device_never_moves_to_the_pool(sqlite_db):
    joined = await _own(sqlite_db)
    await _publish(sqlite_db, goal="Проверить звук на Acer")
    await _join(sqlite_db, "claude", "Fresh")
    async with sqlite_db() as db:
        listening(await db.get(Instance, joined["instance_id"]), utc_naive_now() + timedelta(seconds=1))
        assert (await db.get(RoomTaskRow, ("main", "studio-1"))).responsible == "Acer_Vera"
    later = utc_naive_now() + delivery_issue.ACK + timedelta(seconds=1)
    assert await _step(sqlite_db, later, "studio-1") == (PM_WAITING_ASSIGNEE, "waiting_model")
    async with sqlite_db() as db:
        assert common_pool.DEVICE in (await db.get(Item, (jobs.DELIVERY, "studio-1"))).body["reason"]


@pytest.mark.asyncio
async def test_new_pm_card_waits_with_a_reason_that_can_be_met(sqlite_db, monkeypatch):
    subscription(monkeypatch, registered=False)
    await _join(sqlite_db, "claude", "Fresh")
    key = await office_pm.enqueue(task_id="studio-2", project="Vera", title="Звук на Acer",
                                  goal="Проверить звук", trusted=False, priority=2)
    await pm_turn()
    waiting = await st.require(office_pm.KIND, key)
    assert waiting["state"] == "ready" and waiting["stage"] == office_pm.CHOOSING and office_pm._DEVICE in waiting["reason"]
    assert "назначит" not in waiting["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("goal", "directed"), [
    ("Проверить звук на Acer", True), ("Дополнить отчёт про Acer", False)])
async def test_owner_ready_brief_retries_without_losing_device_admission(sqlite_db, monkeypatch, goal, directed):
    """A real PM intake, delivery retry, and lease boundary for an unrelated registered session."""
    broker = subscription(monkeypatch, registered=False)
    fresh = await _join(sqlite_db, "claude", "Fresh")
    await add(sqlite_db, quota(fresh["instance_id"], "claude", epoch=fresh["epoch"]))
    with owner_acts():
        key = await office_pm.enqueue(task_id="studio-owner", project="Vera", title="Проверка",
                                      goal=goal, trusted=True, priority=2)
    await add(sqlite_db, Item(kind=jobs.DELIVERY, id=key, body={
        "room": "main", "task": key, "state": "queued", "at": jobs.stamp(utc_naive_now())}))
    await pm_turn()
    pm = await st.require(office_pm.KIND, key)
    assert pm["state"] == "ready" and pm["by_owner"] and pm["trusted"]
    assert pm["stage"] == (office_pm.CHOOSING if directed else office_pm.ISSUED)
    await pm_turn()
    with owner_acts():
        assert await office_pm.enqueue(task_id="studio-owner", project="Vera", title="Проверка",
                                       goal=goal, trusted=True, priority=2) == key
    assert broker.await_count == 1
    if directed:
        assert await _step(sqlite_db, utc_naive_now(), key) == (PM_WAITING_ASSIGNEE, "waiting_model")
        async with sqlite_db() as db:
            row = await db.get(RoomTaskRow, ("main", key))
            assert await device_route.owner_text(db, row) == ("Проверка", goal)
            ticket = await db.get(Item, (jobs.DELIVERY, key))
            assert common_pool.DEVICE in ticket.body["reason"]
        assert await _next(fresh, "claude", "Fresh") is None
        with pytest.raises(tasks.TaskBusy, match="common_pool_closed"):
            await _claim(fresh, key)
    else:
        assert await _step(sqlite_db, utc_naive_now(), key) == ("Fresh", "sent")
        assert (await _next(fresh, "claude", "Fresh"))["task_id"] == key
