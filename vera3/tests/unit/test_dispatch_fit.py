"""The dispatcher asks the executor named by the author and offers a card only to a session able to do it."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from dashboard.console.inbox.problem_details import active_reasons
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
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import delivery_accept, delivery_issue, selection
from vera_shared.office import (
    common_pool,
    fitness,
    pm_executor_selection,
    pm_owner_choice,
    waiting_cards,
)
from vera_shared.office.device_places import places
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import task_queue, tasks
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.policy import SOURCE_CONFIRMED, SOURCE_UNCERTAIN_PREFIX

PULL = [{"kind": "url", "ref": "https://github.com/example/demo/pull/7", "excerpt": ""}]
CHAT = {"name": "CHAT-PC"}
WINDOWS, LINUX = {"os": "Windows 11"}, {"os": "Ubuntu 24.04"}
BOTH = frozenset({"acer", "asus"})


@pytest.mark.parametrize("text", [
    "Сверь `Windows` в списке платформ",
    "Сверь ``Windows`` в справочнике",
    "Проверь C:\\Windows и /etc/windows",
    "Изучи https://example.test/build/Windows",
    "Исправь адрес Windows@example.test",
    "Проверь windows.yml, test_windows и windows-build",
    "Проверь Windows-релиз.yml",
    "Значение ключа Windows переименовали",
    "Исправь настройку Windows",
    "Проверь ключ: Windows",
    "Сверь переменную Windows",
])
def test_os_in_technical_names_does_not_require_windows(text):
    assert not fitness.text_needs(text).windows


@pytest.mark.parametrize("text", [
    "Проверь на Windows.",
    "Нужен компьютер с Windows 11.",
    "Проверь на Windows-ноутбуке.",
    "Проверь ключ настройки и запусти на Windows.",
    "Выгрузи windows.yml и проверь на Windows.",
    "Собрать выпуск для винды.",
])
def test_requested_os_still_requires_windows(text):
    assert fitness.text_needs(text).windows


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
        await add(sqlite_db, _grant("muai", "dot"))
    now = await _card(sqlite_db, responsible="helper", refs=PULL)
    assert await _step(sqlite_db, now) == ("helper", "sent")
    missed = now + delivery_issue.ACK + timedelta(seconds=5)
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
        assert await pm_executor_selection.eligible(db, row, utc_naive_now(), ranked) == (able["instance_id"],)
        row.next_action = "Поправить форму"
        assert await pm_executor_selection.eligible(db, row, utc_naive_now(), ranked) == ranked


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
    assert await _step(sqlite_db, now + delivery_issue.ACK + timedelta(seconds=5)) == ("Fresh", "sent")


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
        await add(sqlite_db, _grant("muai", "dot"))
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
    ("Проверить звук на Acer и на Asus", "tech", None, fitness.Needs(devices=BOTH)),
    ("Проверить звук на Acer или Asus", "tech", None, fitness.Needs(devices=BOTH, either=True)),
])
def test_needs_come_from_the_request(text, role, refs, expected):
    assert fitness.text_needs(text, role, refs=refs) == expected


@pytest.mark.parametrize("text", [
    "Выключи звук на Asus и Acer", "Выключи звук на Асусе и Эйсере", "Проверь на Acer и на Asus",
    "Проверь на Acer, Asus", "Проверь на ноутбуках Acer и Asus", "Проверь на ноутбуке Acer и Asus",
    "Проверь оба ноутбука", "Проверь оба моих ноутбука", "Выключи звук на обоих ноутбуках",
    "Выключи звук на обоих: Acer и Asus", "Обнови на обоих компьютерах, Acer или Asus", "Проверь на Acer и/или Asus",
    "Проверь на Acer, потом на Asus", "На Acer проверь форму или текст, потом на Asus",
    "Проверь на Acer или Asus. На Acer сначала", "device=acer; device=asus", "В любом случае проверь на Acer и Asus",
])
def test_every_named_device_is_needed(text):
    assert places(text) == (BOTH, False)


@pytest.mark.parametrize("text", [
    "Проверь на Acer или Asus", "Проверь на Acer или на Asus", "Проверь на Эйсере либо на Асусе",
    "Проверь на ноутбуке Acer или Asus", "Проверь на любом ноутбуке", "Проверь на любом из моих ноутбуков",
    "Проверь на любом: Acer, Asus", "Проверь на одном из ноутбуков", "Проверь на любом ноутбуке, Acer и Asus",
])
def test_any_of_the_devices_will_do(text):
    assert places(text) == (BOTH, True)


@pytest.mark.parametrize(("text", "names"), [
    ("Проверь звук на Acer", {"acer"}), ("Цена на Asus и Acer", set()), ("Отзывы на оба ноутбука", set()),
    ("Исправить оба поля", set()), ("Проверить вёрстку на всех устройствах", set()),
    ("Проверено на Acer и Asus, осталось выпустить", set()), ("Передать Acer_Vera и Acer Office", set()),
])
def test_other_wordings_name_no_list(text, names):
    assert places(text) == (names, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Acer", "Asus", "LAB-7", None])
async def test_one_session_never_covers_two_devices(sqlite_db, name):
    joined = await _member(sqlite_db, "dot", "Acer_Vera", {"name": name} if name else None)
    now = await _card(sqlite_db, text="Выключи звук на Asus и Acer")
    assert await _step(sqlite_db, now) == (SERVER_DISPATCHER, "waiting_executor")
    reason = await _reason(sqlite_db)
    assert "устройства acer и asus" in reason and "разделите карточку" in reason
    assert await _next(joined, "dot", "Acer_Vera") is None
    warning = (await _claim(joined, "dot", "Acer_Vera"))["warning"]
    left = {"Acer": "устройство asus", "Asus": "устройство acer"}.get(name, "устройства acer и asus")
    assert f"не подтверждает: {left}." in warning


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "able"), [("Acer", True), ("Asus", True), ("LAB-7", False), (None, False)])
async def test_either_device_is_enough_when_the_request_says_so(sqlite_db, name, able):
    joined = await _member(sqlite_db, "dot", "Acer_Vera", {"name": name} if name else None)
    now = await _card(sqlite_db, text="Проверь звук на Asus или Acer")
    assert await _step(sqlite_db, now) == (("Acer_Vera", "sent") if able else (SERVER_DISPATCHER, "waiting_executor"))
    assert able or "устройство acer или asus" in await _reason(sqlite_db)
    assert bool(await _next(joined, "dot", "Acer_Vera")) is able


@pytest.mark.asyncio
async def test_contradictory_passport_does_not_cover_both(sqlite_db):
    joined = await _member(sqlite_db, "claude", "Fresh", {"name": "Acer"})
    needs = fitness.Needs(devices=BOTH)
    async with sqlite_db() as db:
        (await db.get(Reg, joined["instance_id"])).machine = "asus"
        await db.flush()
        assert await fitness.missing(db, joined["instance_id"], needs) == needs


async def _owner_choice(sqlite_db, name):
    async with sqlite_db() as db:
        await record_event(db, room="main", task_id="work", kind="metadata_updated", agent="owner", source_kind="human",
                           data={"before": {"responsible": SERVER_DISPATCHER}, "after": {"responsible": name}})
        (await db.get(RoomTaskRow, ("main", "work"))).responsible = name


@pytest.mark.asyncio
async def test_owner_choice_is_kept_with_a_visible_warning(sqlite_db):
    chosen = await _member(sqlite_db, "dot", "DOT", LINUX)
    able = await _member(sqlite_db, "claude", "Fresh", WINDOWS)
    now = await _card(sqlite_db)
    await _owner_choice(sqlite_db, "DOT")
    for wait in (0, 130, 200, 1200):
        assert (await _step(sqlite_db, now + timedelta(seconds=wait)))[0] == "DOT"
    warning = (await _ticket(sqlite_db))["warning"]
    assert "назначил владелец" in warning and "не подтверждает: Windows" in warning
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        assert warning in (await active_reasons(db, {("main", "work"): SimpleNamespace(state="unassigned")})).values()
        assert warning.rstrip(".") in await waiting_cards._reason(db, row, False)
        assert len(list(await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.text == warning)))) == 1
        ranked = (able["instance_id"], chosen["instance_id"])
        assert await pm_executor_selection.eligible(db, row, now, ranked) == (chosen["instance_id"],)
    assert await _next(able, "claude", "Fresh") is None
    assert "Windows" in (await _claim(chosen, "dot", "DOT"))["warning"]
    with pytest.raises(tasks.TaskBusy):
        await _claim(able, "claude", "Fresh")
    assert await _step(sqlite_db, utc_naive_now()) == ("DOT", "accepted")
    assert (await _ticket(sqlite_db))["unproven"] == "Windows"


@pytest.mark.asyncio
async def test_owner_returning_the_card_to_the_dispatcher_names_nobody(sqlite_db):
    able = await _member(sqlite_db, "claude", "Fresh", WINDOWS)
    now = await _card(sqlite_db)
    async with sqlite_db() as db:
        await record_event(db, room="main", task_id="work", kind="metadata_updated", agent="owner", source_kind="human",
                           data={"before": {"responsible": "DOT"}, "after": {"responsible": SERVER_DISPATCHER}})
        row = await db.get(RoomTaskRow, ("main", "work"))
        row.responsible = SERVER_DISPATCHER
        assert await pm_owner_choice.owner_assigned(db, row)
        assert await pm_executor_selection.eligible(db, row, now, (able["instance_id"],)) == (able["instance_id"],)


@pytest.mark.asyncio
async def test_suitable_owner_choice_has_no_warning(sqlite_db):
    await _member(sqlite_db, "dot", "DOT", WINDOWS)
    now = await _card(sqlite_db)
    await _owner_choice(sqlite_db, "DOT")
    assert await _step(sqlite_db, now) == ("DOT", "sent")
    assert not (await _ticket(sqlite_db)).get("warning")


@pytest.mark.asyncio
async def test_another_suitable_session_of_the_account_accepts(sqlite_db):
    pair = [await _member(sqlite_db, "helper", f"helper-{n}", WINDOWS, "claude-code") for n in (1, 2)]
    now = await _card(sqlite_db, responsible="helper", refs=PULL)
    assert await _step(sqlite_db, now) == ("helper", "sent")
    asked = (await _ticket(sqlite_db))["instance"]
    n = next(n for n in (1, 2) if pair[n - 1]["instance_id"] != asked)
    async with sqlite_db() as db:  # a new registration without a passport of its own
        (await db.get(Instance, pair[n - 1]["instance_id"])).epoch += 1
    assert await _next(pair[n - 1], "helper", f"helper-{n}") is None
    async with sqlite_db() as db:
        (await db.get(Instance, pair[n - 1]["instance_id"])).epoch -= 1
    assert await _next(pair[n - 1], "helper", f"helper-{n}")
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        moment = utc_naive_now()
        assert await delivery_accept._accepted(db, row, moment, recipient="helper") == {"via": "lease"}
        assert await delivery_accept._accepted(db, row, moment, recipient="other") is None
        row.holder_epoch += 1
        assert await delivery_accept._accepted(db, row, moment, recipient="helper") is None
        row.holder_epoch -= 1
        assert await delivery_accept._accepted(db, row, row.lease_until, recipient="helper") is None


@pytest.mark.asyncio
async def test_personal_card_stays_with_its_two_recipients(sqlite_db):
    able = await _member(sqlite_db, "claude", "Fresh", WINDOWS, "claude-code")
    dot = await _member(sqlite_db, "dot", "DOT", LINUX)
    now = await _card(sqlite_db, responsible="Fresh")
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "work"))
        row.personal = True
        assert not await fitness.withheld(db, row, dot["instance_id"])
        assert await pm_executor_selection.eligible(db, row, now, (able["instance_id"], dot["instance_id"])) == (
            dot["instance_id"],)
    assert await _step(sqlite_db, now) == ("DOT", "sent")
    assert await _next(able, "claude", "Fresh") is None
    held = await _claim(able, "claude", "Fresh")
    assert held["lease_holder"] == "claude"
    await tasks.release(room="main", task_id="work", agent="claude", fencing_token=held["fencing_token"],
                        instance=able["instance"], status="open")
    assert not await task_queue.next_task(room="main", project=None, account=None, lease_seconds=60, agent="vera",
                                          session=None, relay=True)
    assert await _next(dot, "dot", "DOT")


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
async def test_voice_request_still_waits_for_its_confirmation(sqlite_db, confirmed):
    able = await _member(sqlite_db, "claude", "Fresh", WINDOWS, "claude-code")
    row = task("help-vc-7", next_action="Проверить звук в Windows",
               refs=[{"kind": "event", "ref": SOURCE_UNCERTAIN_PREFIX + "7"},
                     *([{"kind": "event", "ref": SOURCE_CONFIRMED}] if confirmed else [])])
    await add(sqlite_db, row)
    relay = {"room": "main", "project": None, "account": None, "lease_seconds": 60, "agent": "vera", "session": None}
    if not confirmed:
        assert await _next(able, "claude", "Fresh") is None
        with pytest.raises(tasks.TaskBusy, match="unconfirmed voice"):
            await tasks.claim(room="main", task_id="help-vc-7", agent="claude", session="Fresh",
                              instance=able["instance"], lease_seconds=60)
    assert bool(await task_queue.next_task(**relay, relay=True)) is confirmed
