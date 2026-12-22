"""A named device decides who may take the work. An unclear mention only closes the common pool."""
from datetime import timedelta

import pytest
from dashboard.console import office_pm
from dashboard.console.inbox import delivery, jobs
from dashboard.console.studio_team import state as st
from office_pm_helpers import subscription
from test_device_delivery import _setup
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from test_open_pool import _join
from test_pool_rules import _claim, _step
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import common_pool, device_route
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room.task_errors import TaskBusy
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
    "Запускать не на Acer", "Сделать как на Acer", "Проверить звук Acer", "Acer: нет звука", "Написать на Acer Vera",
    "Проверить на Acer и Asus", "На Acer работает, на сервере нет", "Цена на Asus. Проверить звук на Acer",
    "Проверено на Acer, осталось выпустить", "Собрал на Acer, дальше PR",
])
def test_unclear_mention_binds_nothing_and_closes_the_pool(text):
    assert device_route._scan((text,)) == (set(), True)


@pytest.mark.parametrize("text", [
    None, "", "Поле формы", "Дополнить отчёт про Acer", "Статья о ноутбуке Acer", "Передать Acer_Vera",
    "Ответ для Acer-Vera", "Открыть acer.com", "Уточнить на ПК Windows",
])
def test_subject_or_session_name_changes_nothing(text):
    assert not device_route.mentioned(text)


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
@pytest.mark.parametrize("project", ["Vera", "Office", "academy"])
@pytest.mark.parametrize("text", ["Проверить звук на Acer", "Проверить звук Acer"])
async def test_pool_is_not_offered_a_device_card(sqlite_db, project, text):
    await _join(sqlite_db, "claude", "Fresh")
    target, state, reason = await _offer(sqlite_db, text, project)
    assert (target, state) == (SERVER_DISPATCHER, "waiting_executor") and common_pool.DEVICE in reason


@pytest.mark.asyncio
async def test_mere_mention_still_reaches_the_pool(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    assert await _offer(sqlite_db, "Дополнить отчёт про Acer") == ("Fresh", "sent", "")


@pytest.mark.asyncio
async def test_unclear_card_keeps_the_projects_own_session(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    await _join(sqlite_db, "dot", "Acer_Vera")
    assert await _offer(sqlite_db, "Проверить звук Acer") == ("Acer_Vera", "sent", "")


@pytest.mark.asyncio
async def test_device_added_after_the_offer_closes_it(sqlite_db):
    joined = await _join(sqlite_db, "claude", "Fresh")
    assert (await _offer(sqlite_db, "Проверить звук"))[0] == "Fresh"
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "work"))).next_action = "Проверить звук на Acer"
    with pytest.raises(TaskBusy, match="common_pool_closed"):
        await _claim(joined)
    later = utc_naive_now() + timedelta(seconds=5)
    assert await _step(sqlite_db, later) == (SERVER_DISPATCHER, "waiting_executor")


@pytest.mark.asyncio
async def test_pm_card_with_a_late_device_leaves_the_pool(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    row = {"id": "studio-1", "project": "Vera", "title": "Поле", "goal": "Поле", "event_id": None, "priority": 2,
           "trusted": False, "state": "running", "attempts": 1, "until": "9999", "sources": ["studio-1"],
           "brief": "Проверить звук", "models": ["sonnet"], "qa_required": False}
    await add(sqlite_db, Item(kind=office_pm.KIND, id="studio-1", body=row),
              Item(kind=jobs.DELIVERY, id="studio-1", body={
                  "room": "main", "task": "studio-1", "state": "queued", "at": jobs.stamp(utc_naive_now())}))
    await office_pm._publish(row)
    async with sqlite_db() as db:
        card = await db.get(RoomTaskRow, ("main", "studio-1"))
        assert card.responsible == "Fresh"
        card.next_action = "Проверить звук Acer"
    later = utc_naive_now() + timedelta(seconds=5)
    assert await _step(sqlite_db, later, "studio-1") == (SERVER_DISPATCHER, "waiting_model")
    async with sqlite_db() as db:
        assert common_pool.DEVICE in (await db.get(Item, (jobs.DELIVERY, "studio-1"))).body["reason"]


@pytest.mark.asyncio
async def test_new_pm_card_waits_with_the_reason(sqlite_db, monkeypatch):
    subscription(monkeypatch, registered=False)
    await _join(sqlite_db, "claude", "Fresh")
    key = await office_pm.enqueue(task_id="studio-2", project="Vera", title="Звук на Acer",
                                  goal="Проверить звук", trusted=False, priority=2)
    assert await office_pm.tick()
    waiting = await st.require(office_pm.KIND, key)
    assert waiting["state"] == "retry" and common_pool.DEVICE in waiting["reason"]
