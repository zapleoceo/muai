"""The dispatcher asks the executor named by the author and offers a card only to a session able to do it."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import delivery, fitness, jobs, selection
from sqlalchemy import select
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from test_open_pool import _grant, _join
from test_pool_rules import _step
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import task_queue
from vera_shared.timeutil import utc_naive_now

PULL = [{"kind": "url", "ref": "https://github.com/example/demo/pull/7", "excerpt": ""}]
CHAT = {"name": "CHAT-PC"}


async def _member(sqlite_db, principal, name, hardware=None, client=None, **fields):
    joined = await _join(sqlite_db, principal, name)
    ident, epoch = joined["instance_id"], joined["epoch"]
    await add(sqlite_db, Reg(executor_id=ident, principal=principal, epoch=epoch, runtime="Room MCP",
                             machine="", hardware=hardware, **fields))
    if client:
        await add(sqlite_db, Report(executor_id=ident, at=utc_naive_now(), body={
            "runtime_settings": {"epoch": epoch, "declaration": {"client": client}}}))
    return joined


async def _card(sqlite_db, *, responsible=SERVER_DISPATCHER, text="Собрать выпуск для Windows", refs=()):
    now, row = utc_naive_now(), task("work", next_action=text, refs=list(refs))
    row.project, row.responsible = "Vera", responsible
    await add(sqlite_db, row, Item(kind=jobs.DELIVERY, id="work", body={
        "id": "work", "room": "main", "task": "work", "state": "queued", "at": jobs.stamp(now)}))
    return now


async def _asked(sqlite_db):
    async with sqlite_db() as db:
        return list(await db.scalars(select(RoomMessageRow.to_agent).where(
            RoomMessageRow.message_id.startswith("inbox-issue-")).order_by(RoomMessageRow.id)))


async def _reason(sqlite_db):
    async with sqlite_db() as db:
        return (await db.get(Item, (jobs.DELIVERY, "work"))).body.get("reason") or ""


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [True, False])
async def test_named_account_is_asked_and_the_author_never_replaces_it(sqlite_db, granted):
    # Even an able author does not get back the card that it gave to somebody else.
    await _member(sqlite_db, "dot", "DOT", {"os": "Windows 11", "name": "CHAT-PC"})
    await _member(sqlite_db, "helper", "helper-main", {"os": "Windows 11"})
    if granted:
        await add(sqlite_db, _grant("vera", "dot"))
    now = await _card(sqlite_db, responsible="helper", refs=PULL)
    assert await _step(sqlite_db, now) == ("helper", "sent")
    missed = now + delivery.ACK + timedelta(seconds=5)
    assert await _step(sqlite_db, missed) == ("helper", "waiting_executor")
    assert "helper" in await _reason(sqlite_db) and "Windows" in await _reason(sqlite_db)
    assert await _step(sqlite_db, missed + timedelta(seconds=30)) == ("helper", "waiting_executor")
    assert await _step(sqlite_db, missed + timedelta(minutes=3)) == ("helper", "sent")
    assert await _asked(sqlite_db) == ["helper", "helper"]


@pytest.mark.asyncio
async def test_any_session_of_the_named_account_takes_the_card(sqlite_db):
    joined = await _member(sqlite_db, "helper", "helper-main")
    other = await _join(sqlite_db, "claude", "Fresh")
    now = await _card(sqlite_db, responsible="helper")
    assert await _step(sqlite_db, now) == ("helper", "sent")
    args = {"room": "main", "project": None, "account": None, "lease_seconds": 120}
    assert not await task_queue.next_task(**args, agent="claude", session="Fresh", instance=other["instance"])
    assert await task_queue.next_task(**args, agent="helper", session="helper-main", instance=joined["instance"])
    assert await _step(sqlite_db, utc_naive_now()) == ("helper", "accepted")


@pytest.mark.asyncio
async def test_unanswered_card_moves_to_another_able_executor(sqlite_db):
    await _member(sqlite_db, "helper", "helper-main")
    await _member(sqlite_db, "claude", "Fresh", {"os": "Windows 11"})
    now = await _card(sqlite_db, responsible="helper")
    assert await _step(sqlite_db, now) == ("helper", "sent")
    assert await _step(sqlite_db, now + delivery.ACK + timedelta(seconds=5)) == ("Fresh", "sent")


@pytest.mark.asyncio
async def test_paused_assignee_keeps_the_card_without_a_request(sqlite_db):
    await _member(sqlite_db, "helper", "helper-main", paused_until=utc_naive_now() + timedelta(hours=1))
    now = await _card(sqlite_db, responsible="helper-main")
    assert await _step(sqlite_db, now) == ("helper-main", "waiting_executor")
    assert await _asked(sqlite_db) == []


@pytest.mark.asyncio
async def test_unknown_name_goes_to_the_ordinary_choice(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    now = await _card(sqlite_db, responsible="editor", text="Поле")
    assert await _step(sqlite_db, now) == ("Fresh", "sent")


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [True, False])
@pytest.mark.parametrize(("hardware", "client", "text", "refs", "able"), [
    (CHAT, None, "Собрать выпуск для Windows", (), False),
    (CHAT, None, "Поправить форму", PULL, False),
    (None, None, "Поправить форму", PULL, False),
    ({"os": "Ubuntu 24.04"}, None, "Собрать выпуск для Windows", (), False),
    ({"os": "Windows 11"}, "claude-desktop", "Собрать выпуск для Windows", (), False),
    ({"os": "Windows 11"}, None, "Собрать выпуск для Windows", PULL, True),
    ({"os": "Ubuntu 24.04"}, None, "Поправить форму", PULL, True),
    (CHAT, "claude-code", "Поправить форму", PULL, True),
    (CHAT, None, "Поправить форму", (), True),
])
async def test_passport_decides_who_gets_the_card(sqlite_db, granted, hardware, client, text, refs, able):
    await _member(sqlite_db, "dot", "DOT", hardware, client)
    if granted:
        await add(sqlite_db, _grant("vera", "dot"))
    now = await _card(sqlite_db, text=text, refs=refs)
    assert await _step(sqlite_db, now) == (("DOT", "sent") if able else (SERVER_DISPATCHER, "waiting_executor"))
    if not able:
        assert "паспорт подтверждает" in await _reason(sqlite_db) and not await _asked(sqlite_db)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "able"), [
    ("Acer", True), ("Asus", False), ("Облачный контейнер (не Acer)", False), (None, True)])
async def test_passport_of_another_computer_rejects_a_device_card(sqlite_db, name, able):
    await _member(sqlite_db, "dot", "Acer_Vera", {"name": name} if name else None)
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), "Vera", "Проверить звук на Acer")
    assert list(routes) == (["Acer_Vera"] if able else [])


@pytest.mark.parametrize(("text", "role", "refs", "expected"), [
    ("Поправить форму", "tech", None, fitness.Needs()),
    ("Вернуть экран в Windows-релиз", "tech", None, fitness.Needs(windows=True)),
    ("Ответить клиенту про Windows", "reply", None, fitness.Needs()),
    ("Ответить клиенту", "reply", PULL, fitness.Needs(code=True)),
    ("Проверить звук на Acer", "tech", None, fitness.Needs(device="acer")),
    ("Сравнить звук на Acer и на Asus", "tech", None, fitness.Needs()),
])
def test_needs_come_from_the_request(text, role, refs, expected):
    assert fitness.text_needs(text, role, refs=refs) == expected
