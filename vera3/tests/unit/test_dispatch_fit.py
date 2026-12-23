"""The dispatcher asks the executor named by the author and offers a card only to a session able to do it."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import delivery, jobs, selection
from sqlalchemy import select
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from test_open_pool import _grant, _join
from test_pool_rules import _step
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import common_pool, fitness, pm_models
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import task_queue, tasks
from vera_shared.timeutil import utc_naive_now

PULL = [{"kind": "url", "ref": "https://github.com/example/demo/pull/7", "excerpt": ""}]
CHAT = {"name": "CHAT-PC"}
WINDOWS, LINUX = {"os": "Windows 11"}, {"os": "Ubuntu 24.04"}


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


async def _ticket(sqlite_db):
    async with sqlite_db() as db:
        return (await db.get(Item, (jobs.DELIVERY, "work"))).body


async def _reason(sqlite_db):
    return (await _ticket(sqlite_db)).get("reason") or ""


async def _next(joined, principal, session):
    return await task_queue.next_task(room="main", project=None, account=None, lease_seconds=120, agent=principal,
                                      session=session, instance=joined["instance"])


async def _claim(joined, principal, session):
    return await tasks.claim(room="main", task_id="work", agent=principal, session=session,
                             instance=joined["instance"], lease_seconds=120)


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [True, False])
async def test_named_account_is_asked_and_the_author_never_replaces_it(sqlite_db, granted):
    # Even an able author does not get back the card that it gave to somebody else.
    await _member(sqlite_db, "dot", "DOT", WINDOWS, "codex-cli")
    joined = await _member(sqlite_db, "helper", "helper-main", WINDOWS, "claude-code")
    async with sqlite_db() as db:  # it takes only what is addressed to it, nothing from the common pool
        inst = await db.get(Instance, joined["instance_id"])
        inst.client_info = {**inst.client_info, "rules_version": 0}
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
@pytest.mark.parametrize("name", ["helper", "helper-main"])
@pytest.mark.parametrize("hardware", [LINUX, CHAT, None])
async def test_named_executor_that_does_not_fit_gets_no_request(sqlite_db, name, hardware):
    await _member(sqlite_db, "helper", "helper-main", hardware, "claude-code")
    await _member(sqlite_db, "dot", "DOT", WINDOWS, "codex-cli")
    now = await _card(sqlite_db, responsible=name, refs=PULL)
    for wait in (0, 30, 60):
        assert await _step(sqlite_db, now + timedelta(seconds=wait)) == (name, "waiting_executor")
    assert f"Паспорт {name} не подтверждает: Windows." in await _reason(sqlite_db)
    assert await _asked(sqlite_db) == []


@pytest.mark.asyncio
async def test_known_name_that_does_not_fit_keeps_the_card_without_a_request(sqlite_db):
    await _member(sqlite_db, "dot", "DOT", CHAT)
    now = await _card(sqlite_db, responsible="DOT")
    assert await _step(sqlite_db, now) == ("DOT", "waiting_executor")
    assert "Паспорт DOT не подтверждает: Windows." in await _reason(sqlite_db) and not await _asked(sqlite_db)
    async with sqlite_db() as db:
        (await db.scalar(select(Reg))).hardware = WINDOWS
    assert await _step(sqlite_db, now + timedelta(seconds=30)) == ("DOT", "sent")
    assert await _asked(sqlite_db) == ["dot"]


@pytest.mark.asyncio
async def test_only_the_suitable_session_of_the_account_accepts(sqlite_db):
    able = await _member(sqlite_db, "helper", "helper-win", WINDOWS, "claude-code")
    other = await _member(sqlite_db, "helper", "helper-linux", LINUX, "claude-code")
    now = await _card(sqlite_db, responsible="helper", refs=PULL)
    assert await _step(sqlite_db, now) == ("helper", "sent")
    ticket = await _ticket(sqlite_db)
    assert (ticket["instance"], ticket["epoch"]) == (able["instance_id"], able["epoch"])
    async with sqlite_db() as db:
        assert "helper-win" in await db.scalar(select(RoomMessageRow.body))
    visit = task_queue_visit(other)
    assert not await task_queue.next_task(
        room="main", project=None, account=None, lease_seconds=120, agent="helper", session="helper-linux",
        instance=other["instance"], visit=visit)
    assert any("Windows" in reason for reason in visit.reasons)
    assert (await _next(able, "helper", "helper-win"))["holder_instance"] == able["instance_id"]
    assert await _step(sqlite_db, utc_naive_now()) == ("helper", "accepted")


def task_queue_visit(joined):
    from vera_shared.room.visit import Visit
    return Visit("main", "helper", joined["instance"], None)


@pytest.mark.asyncio
async def test_claim_by_an_unsuitable_session_does_not_confirm_the_request(sqlite_db):
    await _member(sqlite_db, "helper", "helper-win", WINDOWS)
    other = await _member(sqlite_db, "helper", "helper-linux", LINUX)
    now = await _card(sqlite_db, responsible="helper")
    assert await _step(sqlite_db, now) == ("helper", "sent")
    assert "Windows" in (await _claim(other, "helper", "helper-linux"))["warning"]
    assert await _step(sqlite_db, utc_naive_now()) == ("helper", "protected")


@pytest.mark.asyncio
async def test_claim_by_number_is_given_with_a_warning(sqlite_db):
    joined = await _member(sqlite_db, "claude", "Fresh", LINUX)
    await _card(sqlite_db)
    taken = await _claim(joined, "claude", "Fresh")
    assert taken["lease_holder"] == "claude" and "Windows" in taken["warning"]
    assert "warning" not in await _claim(joined, "claude", "Fresh")
    async with sqlite_db() as db:
        event = await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "claimed"))
        assert event.data["warning"] == taken["warning"]


@pytest.mark.asyncio
async def test_suitable_claim_has_no_warning(sqlite_db):
    joined = await _member(sqlite_db, "claude", "Fresh", WINDOWS)
    await _card(sqlite_db)
    assert "warning" not in await _claim(joined, "claude", "Fresh")


@pytest.mark.asyncio
async def test_next_skips_an_unsuitable_card(sqlite_db):
    joined = await _member(sqlite_db, "claude", "Fresh", LINUX)
    await _card(sqlite_db)
    plain = task("plain", next_action="Поправить форму")
    plain.project, plain.priority = "Vera", 3
    await add(sqlite_db, plain)
    assert (await _next(joined, "claude", "Fresh"))["task_id"] == "plain"
    assert await _next(joined, "claude", "Fresh") is None


@pytest.mark.asyncio
async def test_ordinary_card_needs_no_passport(sqlite_db):
    joined = await _join(sqlite_db, "claude", "Fresh")
    now = await _card(sqlite_db, text="Поправить форму")
    assert await _step(sqlite_db, now) == ("Fresh", "sent")
    assert await _next(joined, "claude", "Fresh")
    assert await _step(sqlite_db, utc_naive_now()) == ("Fresh", "accepted")


@pytest.mark.asyncio
async def test_offers_go_only_to_suitable_sessions(sqlite_db):
    able = await _member(sqlite_db, "claude", "Fresh", WINDOWS)
    other = await _member(sqlite_db, "helper", "helper-main", LINUX)
    await _card(sqlite_db)
    ranked = (other["instance_id"], able["instance_id"])
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        assert await pm_models.eligible(db, row, utc_naive_now(), ranked) == (able["instance_id"],)
        row.next_action = "Поправить форму"
        assert await pm_models.eligible(db, row, utc_naive_now(), ranked) == ranked


@pytest.mark.asyncio
async def test_passport_of_the_previous_registration_proves_nothing(sqlite_db):
    joined = await _member(sqlite_db, "claude", "Fresh", WINDOWS, "claude-code")
    needs = fitness.Needs(code=True, windows=True)
    async with sqlite_db() as db:
        assert await fitness.fits(db, joined["instance_id"], needs)
        (await db.get(Instance, joined["instance_id"])).epoch += 1
        assert await fitness.missing(db, joined["instance_id"], needs) == needs


@pytest.mark.asyncio
async def test_unanswered_card_moves_to_another_able_executor(sqlite_db):
    await _member(sqlite_db, "helper", "helper-main", WINDOWS)
    await _member(sqlite_db, "claude", "Fresh", {"os": "Windows 11"})
    now = await _card(sqlite_db, responsible="helper")
    assert await _step(sqlite_db, now) == ("helper", "sent")
    assert await _step(sqlite_db, now + delivery.ACK + timedelta(seconds=5)) == ("Fresh", "sent")


@pytest.mark.asyncio
async def test_paused_assignee_keeps_the_card_without_a_request(sqlite_db):
    await _member(sqlite_db, "helper", "helper-main", WINDOWS, paused_until=utc_naive_now() + timedelta(hours=1))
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
    ({"os": "Windows 11"}, None, "Собрать выпуск для Windows", PULL, False),
    ({"os": "Windows 11"}, None, "Собрать выпуск для Windows", (), True),
    ({"os": "Windows 11"}, "claude-code", "Собрать выпуск для Windows", PULL, True),
    ({"os": "Ubuntu 24.04", "name": "Acer"}, None, "Поправить форму", PULL, False),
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
    ("Acer", True), ("Asus", False), ("Облачный контейнер (не Acer)", False), (None, False)])
async def test_passport_of_another_computer_rejects_a_device_card(sqlite_db, name, able):
    joined = await _member(sqlite_db, "dot", "Acer_Vera", {"name": name} if name else None)
    await _card(sqlite_db, text="Проверить звук на Acer")
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), "Vera", "Проверить звук на Acer")
        row, inst = await db.get(RoomTaskRow, ("main", "work")), await db.get(Instance, joined["instance_id"])
        assert await common_pool._same_computer(db, row, inst) is able
    assert list(routes) == (["Acer_Vera"] if able else [])
    assert bool(await _next(joined, "dot", "Acer_Vera")) is able


@pytest.mark.parametrize(("text", "role", "refs", "expected"), [
    ("Поправить форму", "tech", None, fitness.Needs()),
    ("Вернуть экран в Windows-релиз", "tech", None, fitness.Needs(windows=True)),
    ("Ответить клиенту про Windows", "reply", None, fitness.Needs()),
    ("Ответить клиенту", "reply", PULL, fitness.Needs(code=True)),
    ("Проверить звук на Acer", "tech", None, fitness.Needs(devices=frozenset({"acer"}))),
    ("Проверить звук на Acer и на Asus", "tech", None, fitness.Needs(devices=frozenset({"acer", "asus"}))),
])
def test_needs_come_from_the_request(text, role, refs, expected):
    assert fitness.text_needs(text, role, refs=refs) == expected
