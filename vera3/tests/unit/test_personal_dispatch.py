"""«Личное» does not choose the executor: access and the passport do, and the wait names the real shortage."""
from datetime import timedelta

import pytest
from dashboard import personal_watch
from sqlalchemy import select
from test_dispatch_fit import LINUX, WINDOWS, _asked, _member, _next, _reason, _ticket
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from test_pool_rules import _step
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import delivery_hold, delivery_issue, selection
from vera_shared.office import personal_wait
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.owner_mail import box
from vera_shared.room.personal import is_personal
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
SECRET = "Собрать выпуск для Windows, синтетический секрет"
WAITS = (SERVER_DISPATCHER, "waiting_executor")


async def _personal(sqlite_db, project="personal", text=SECRET):
    now, row = utc_naive_now(), task("work", next_action=text)
    row.project, row.responsible, row.personal = project, SERVER_DISPATCHER, True
    await add(sqlite_db, row, Item(kind=jobs.DELIVERY, id="work", body={
        "id": "work", "room": "main", "task": "work", "state": "queued", "at": jobs.stamp(now)}))
    return now


async def _busy(sqlite_db, joined, principal, session):
    row = task("held-" + session)
    row.project, row.status = "Vera", "in_progress"
    row.lease_holder, row.holder_session, row.holder_instance = principal, session, joined["instance_id"]
    row.holder_epoch, row.lease_until = joined["epoch"], utc_naive_now() + timedelta(hours=1)
    await add(sqlite_db, row)


async def _keepers(sqlite_db):
    for principal, name in (("dot", "DOT"), ("claude-duet", "Duet")):
        await _busy(sqlite_db, await _member(sqlite_db, principal, name, WINDOWS, "claude-code"), principal, name)


async def _obstacle(sqlite_db):
    async with sqlite_db() as db:
        return await delivery_hold.obstacle(db, await db.get(RoomTaskRow, ("main", "work")), utc_naive_now())


async def _told(sqlite_db):
    """Everything the Office wrote about the card, where an executor without access could meet it."""
    async with sqlite_db() as db:
        messages = list(await db.scalars(select(RoomMessageRow.body)))
        events = list(await db.scalars(select(RoomTaskEventRow.text).where(RoomTaskEventRow.task_id == "work")))
    return " ".join([*messages, *filter(None, events), await _reason(sqlite_db)])


async def test_free_windows_executor_gets_a_personal_card_while_dot_and_duet_are_busy(sqlite_db):
    await _keepers(sqlite_db)
    barred = await _member(sqlite_db, "broker-claude", "Server", WINDOWS, "claude-code")
    unproven = await _member(sqlite_db, "claude", "Linux", LINUX, "claude-code")
    now = await _personal(sqlite_db)

    assert await _step(sqlite_db, now) == WAITS
    reason = await _obstacle(sqlite_db)
    assert "подходящие исполнители заняты" in reason and "паспорт" in reason and "нет доступа к проекту" in reason
    assert "Нужен исполнитель, чей паспорт подтверждает: Windows" in await _reason(sqlite_db)
    assert await _next(barred, "broker-claude", "Server") is None
    assert await _next(unproven, "claude", "Linux") is None
    assert await _asked(sqlite_db) == []

    able = await _member(sqlite_db, "claude", "Fresh", WINDOWS, "claude-code")
    assert await _obstacle(sqlite_db) == ""
    # Two minutes later the one-minute wake of DOT is over as well.
    assert await _step(sqlite_db, now + timedelta(minutes=2)) == ("Fresh", "sent")
    assert (await _ticket(sqlite_db))["pool"] and await _asked(sqlite_db) == ["claude"]
    assert await _next(barred, "broker-claude", "Server") is None
    assert await _next(unproven, "claude", "Linux") is None
    held = await _next(able, "claude", "Fresh")
    assert held["holder_instance"] == able["instance_id"] and held["personal"] is True
    assert await _step(sqlite_db, utc_naive_now()) == ("Fresh", "accepted")
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        assert is_personal(row) and row.project == "personal"
    assert "секрет" not in await _told(sqlite_db)


async def test_an_unanswered_personal_card_goes_to_another_suitable_session(sqlite_db):
    """The fallback asks the same questions as the first choice."""
    await _keepers(sqlite_db)
    await _member(sqlite_db, "claude", "Linux", LINUX, "claude-code")
    await _member(sqlite_db, "claude", "First", WINDOWS, "claude-code")
    now = await _personal(sqlite_db)
    assert await _step(sqlite_db, now) == ("First", "sent")
    await _member(sqlite_db, "codex", "Second", WINDOWS, "codex-cli")
    assert await _step(sqlite_db, now + delivery_issue.ACK + timedelta(seconds=5)) == ("Second", "sent")
    assert await _asked(sqlite_db) == ["claude", "codex"]


async def test_the_select_for_a_personal_order_checks_the_passport_too(sqlite_db):
    await _member(sqlite_db, "dot", "DOT", LINUX, "codex-cli")
    assert (await selection.select_executor("personal", "tech", SECRET))[1] is None
    await _member(sqlite_db, "claude", "Fresh", WINDOWS, "claude-code")
    assert (await selection.select_executor("personal", "tech", SECRET))[:2] == ("Fresh", "claude")


async def test_a_personal_card_with_a_named_computer_stays_out_of_the_pool(sqlite_db):
    """The pool cannot prove the computer. The session whose passport names it takes the card from the queue."""
    other = await _member(sqlite_db, "claude", "Other", {**WINDOWS, "name": "Acer"}, "claude-code")
    here = await _member(sqlite_db, "claude", "Here", {**WINDOWS, "name": "Asus"}, "claude-code")
    now = await _personal(sqlite_db, text="Проверить звук на ноутбуке Asus")
    assert await _step(sqlite_db, now) == WAITS
    assert "названо устройство" in await _reason(sqlite_db)
    assert await _next(other, "claude", "Other") is None
    assert (await _next(here, "claude", "Here"))["task_id"] == "work"


@pytest.mark.parametrize("text", ["Ответить Ивану: звук на Asus пропал", "Проверить звук у Acer"])
@pytest.mark.parametrize(("principal", "name"), [("claude-duet", "Duet"), ("dot", "DOT")])
async def test_a_keeper_takes_the_card_it_was_offered_when_a_device_is_only_mentioned(sqlite_db, principal, name, text):
    joined = await _member(sqlite_db, principal, name)
    now = await _personal(sqlite_db, text=text)
    assert await _step(sqlite_db, now) == (name, "sent")
    assert (await _next(joined, principal, name))["task_id"] == "work"


async def test_a_keeper_without_the_named_computer_is_not_asked(sqlite_db):
    duet = await _member(sqlite_db, "claude-duet", "Duet", {**WINDOWS, "name": "Acer"}, "claude-code")
    now = await _personal(sqlite_db, text="Проверить звук на ноутбуке Asus")
    assert await _step(sqlite_db, now) == WAITS
    assert await _next(duet, "claude-duet", "Duet") is None


async def test_a_change_of_the_shortage_updates_the_ticket_and_not_the_journal(sqlite_db):
    now = await _personal(sqlite_db)
    assert await _step(sqlite_db, now) == WAITS
    first = await _reason(sqlite_db)
    await _member(sqlite_db, "claude", "Linux", LINUX, "claude-code")
    assert await _step(sqlite_db, now + timedelta(seconds=30)) == WAITS
    assert first != await _reason(sqlite_db) and "паспорт свободных" in await _reason(sqlite_db)
    async with sqlite_db() as db:
        assert len(list(await db.scalars(select(RoomTaskEventRow.id).where(
            RoomTaskEventRow.kind == "metadata_updated")))) == 1


async def test_the_line_for_the_owner_names_an_absent_assignee(sqlite_db):
    await _member(sqlite_db, "claude", "Fresh", WINDOWS, "claude-code")
    await _personal(sqlite_db)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        row.responsible, row.created_at = "Nina", utc_naive_now() - timedelta(hours=1)
    async with sqlite_db() as db:
        now = utc_naive_now()
        card, = await personal_wait.untaken(db, "main", now)
        assert await personal_wait.obstacle(db, "main", card, now) == "назначен Nina, но задачу не берёт"


@pytest.mark.parametrize(("member", "text"), [
    (None, "причина: на связи нет сессии, которой можно отдать карточку."),
    (("claude", "Linux", LINUX), "причина: паспорт свободных исполнителей не подтверждает нужную среду."),
    (("claude", "Fresh", WINDOWS), "свободный исполнитель есть, но карточку ещё не взял."),
])
async def test_the_counter_for_the_owner_names_the_actual_cause(sqlite_db, monkeypatch, member, text):
    monkeypatch.setattr(personal_watch, "digest_time", lambda now: True)
    if member:
        await _member(sqlite_db, *member, "claude-code")
    await _personal(sqlite_db)
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "work"))).created_at = utc_naive_now() - timedelta(hours=1)
    await personal_watch.check_personal()
    async with sqlite_db() as db:
        row, = await db.scalars(select(Item).where(Item.kind == box.KIND))
    assert row.body["plain"].startswith("Личных карточек без исполнителя: 1") and text in row.body["plain"]


async def test_every_missed_request_of_a_named_executor_is_journaled(sqlite_db):
    joined = await _member(sqlite_db, "helper", "helper-main", WINDOWS, "claude-code")
    now = await _personal(sqlite_db)
    async with sqlite_db() as db:
        row, inst = await db.get(RoomTaskRow, ("main", "work")), await db.get(Instance, joined["instance_id"])
        row.responsible, row.created_by = "helper", "dot"
        inst.client_info = {**inst.client_info, "rules_version": 0}  # only what is addressed to it, no pool
    missed = now + delivery_issue.ACK + timedelta(seconds=5)
    states = [(await _step(sqlite_db, at))[1] for at in (
        now, missed, missed + timedelta(minutes=3), missed + timedelta(minutes=3) + delivery_issue.ACK + timedelta(seconds=5))]
    assert states == ["sent", "waiting_executor"] * 2
    async with sqlite_db() as db:
        texts = list(await db.scalars(select(RoomTaskEventRow.text).where(
            RoomTaskEventRow.kind == "metadata_updated", RoomTaskEventRow.text.contains("не подтвердил приём"))))
    assert len(texts) == 2
