"""The dispatcher names the real reason when the named executor is on line but not admitted to the card's project."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import jobs
from sqlalchemy import select
from test_dispatch_fit import _asked, _member, _reason
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from test_open_pool import _grant, _join
from test_pool_rules import _step
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
NOBODY = "Сейчас нет свободного исполнителя на связи."


async def _card(sqlite_db, responsible, project="SIM"):
    now, row = utc_naive_now(), task("work", next_action="Поправить форму")
    row.project, row.responsible = project, responsible
    await add(sqlite_db, row, Item(kind=jobs.DELIVERY, id="work", body={
        "id": "work", "room": "main", "task": "work", "state": "queued", "at": jobs.stamp(now)}))
    return now


async def _texts(sqlite_db, text):
    async with sqlite_db() as db:
        return len(list(await db.scalars(select(RoomTaskEventRow.id).where(RoomTaskEventRow.text == text))))


@pytest.mark.parametrize("name", ["Worker", "broker-claude"])
@pytest.mark.parametrize(("grants", "listed"), [
    ((("vera", "broker-claude"), ("aibroker", "broker-claude"), ("veranda", "codex")), "aibroker, vera"),
    ((), "нет действующих допусков"),
])
async def test_named_executor_without_access_is_told_plainly(sqlite_db, name, grants, listed):
    await _join(sqlite_db, "broker-claude", "Worker")
    for project, principal in grants:
        await add(sqlite_db, _grant(project, principal))
    now = await _card(sqlite_db, name)
    expected = f"У {name} нет доступа к проекту SIM. Его проекты: {listed}. Диспетчер повторит подбор."
    for wait in (0, 30, 60, 300):  # every new pass keeps the text and adds no record
        assert await _step(sqlite_db, now + timedelta(seconds=wait)) == (SERVER_DISPATCHER, "waiting_executor")
        assert await _reason(sqlite_db) == expected
        assert await _texts(sqlite_db, expected) == 1
    assert NOBODY not in await _reason(sqlite_db) and await _asked(sqlite_db) == []


async def test_access_is_not_changed_by_the_text(sqlite_db):
    """The project still decides. Granting it lets the same executor get the card."""
    await _join(sqlite_db, "broker-claude", "Worker")
    now = await _card(sqlite_db, "Worker")
    assert await _step(sqlite_db, now) == (SERVER_DISPATCHER, "waiting_executor")
    assert "нет доступа к проекту SIM" in await _reason(sqlite_db)
    await add(sqlite_db, _grant("sim", "broker-claude"))
    assert await _step(sqlite_db, now + timedelta(seconds=30)) == ("Worker", "sent")
    assert await _asked(sqlite_db) == ["broker-claude"]


async def test_admitted_but_busy_executor_keeps_the_card(sqlite_db):
    await _member(sqlite_db, "broker-claude", "Worker", paused_until=utc_naive_now() + timedelta(hours=1))
    await add(sqlite_db, _grant("sim", "broker-claude"))
    now = await _card(sqlite_db, "Worker")
    assert await _step(sqlite_db, now) == ("Worker", "waiting_executor")
    reason = await _reason(sqlite_db)
    assert "нет доступа" not in reason and "остаётся за назначенным исполнителем: Worker" in reason
    assert await _asked(sqlite_db) == []


@pytest.mark.parametrize("presence", ["none", "stale"])
async def test_named_executor_off_line_keeps_the_old_text(sqlite_db, presence):
    if presence == "stale":
        joined = await _join(sqlite_db, "broker-claude", "Worker")
        async with sqlite_db() as db:
            (await db.get(Instance, joined["instance_id"])).last_seen_at = utc_naive_now() - timedelta(days=2)
    now = await _card(sqlite_db, "Worker")
    assert await _step(sqlite_db, now) == (SERVER_DISPATCHER, "waiting_executor")
    reason = await _reason(sqlite_db)
    assert reason.startswith(NOBODY) and "нет доступа" not in reason


async def test_card_without_a_named_executor_keeps_the_old_text(sqlite_db):
    await _join(sqlite_db, "broker-claude", "Worker")
    await add(sqlite_db, _grant("vera", "broker-claude"))
    now = await _card(sqlite_db, SERVER_DISPATCHER)
    for wait in (0, 30):
        assert await _step(sqlite_db, now + timedelta(seconds=wait)) == (SERVER_DISPATCHER, "waiting_executor")
        reason = await _reason(sqlite_db)
        assert reason.startswith(NOBODY) and "нет доступа" not in reason
    assert await _texts(sqlite_db, reason) == 1
