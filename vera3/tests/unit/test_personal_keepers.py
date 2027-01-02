"""Кто ведёт личный контур, когда о невзятой карточке узнаёт владелец и чьё имя сессии освобождается само."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from console_kit import client, console_app
from dashboard import personal_watch
from dashboard.console.pult_operations import OPERATIONS
from sqlalchemy import select
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add
from test_open_pool import _join
from test_pool_rules import _claim
from test_private_recipients import _next
from vera_mcp.room_caller import collect_caller
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import personal_keepers, personal_wait
from vera_shared.owner_mail import box
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.room import personal, privacy, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.lease_names import NAME_FREED, RegistrationConflict
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
PATH = "/console/api/agents/personal-keepers"
KEY = "vera-inbox-7"
DAY = datetime(2026, 12, 29, 6, 0)  # днём у владельца


async def _card(sqlite_db, key: str = KEY, age: timedelta = timedelta(minutes=20), **over) -> None:
    row = task(key)
    row.project, row.responsible, row.title = "personal", None, "Секретный заголовок"
    row.created_at = DAY - age
    for name, value in over.items():
        setattr(row, name, value)
    await add(sqlite_db, row)


async def _lines(sqlite_db) -> list[str]:
    async with sqlite_db() as db:
        rows = await db.scalars(select(Item).where(Item.kind == box.KIND).order_by(Item.id))
        return [row.body["plain"] for row in rows]


async def _silent(sqlite_db, issued: dict, ago: timedelta) -> None:
    async with sqlite_db() as db:
        (await db.get(Instance, issued["instance_id"])).last_seen_at = utc_naive_now() - ago


async def test_a_session_from_the_list_takes_and_reads_a_personal_card(sqlite_db):
    main = await _join(sqlite_db, "dot", "dot-main")
    await _card(sqlite_db)
    held = await _claim(main, KEY, agent="dot", session="dot-main")
    assert held["lease_holder"] == "dot"
    await tasks.release(room="main", task_id=KEY, agent="dot", fencing_token=held["fencing_token"],
                        instance=main["instance"], status="open")
    assert not (await collect_caller("dot", main["instance"])).personal
    await personal_keepers.save_sessions(["dot-main"])
    assert (await collect_caller("dot", main["instance"])).personal
    assert await privacy.reader("dot", main["instance"])
    assert (await _next(main, "dot", "dot-main"))["task_id"] == KEY


async def test_the_list_belongs_to_the_accounts_of_dot(sqlite_db):
    await personal_keepers.save_sessions(["dot-main", " DOT ", "dot-main", ""])
    async with sqlite_db() as db:
        assert await personal_keepers.sessions(db) == ["dot-main"]
    assert personal.private_recipient("codex", "dot-main") and personal.private_recipient("dot", "DOT")
    assert not personal.private_recipient("claude", "dot-main") and not personal.private_recipient("dot", None)
    assert personal.private_recipient("claude-duet", None)
    await personal_keepers.save_sessions([])
    assert not personal.private_recipient("dot", "dot-main") and personal.private_recipient("dot", "DOT")


async def test_another_process_learns_the_list_on_its_next_read(sqlite_db):
    await personal_keepers.save_sessions(["dot-main"])
    personal.add_sessions(())
    assert not personal.private_recipient("dot", "dot-main")
    await personal_keepers.refresh()
    assert personal.private_recipient("dot", "dot-main")


async def test_the_owner_sets_the_list_and_the_time_in_the_pult(sqlite_db, monkeypatch):
    await _join(sqlite_db, "dot", "dot-main")
    await _join(sqlite_db, "claude", "Fresh")
    async with client(console_app()) as page:
        assert (await page.get(PATH)).json() == {"sessions": [], "minutes": 15, "known": ["dot-main"]}
        assert (await page.put(PATH, json={"sessions": ["dot-main"]})).json()["sessions"] == ["dot-main"]
        assert (await page.put(PATH + "/wait", json={"minutes": 30})).json()["minutes"] == 30
        assert (await page.get(PATH)).json()["sessions"] == ["dot-main"]
        assert (await page.put(PATH + "/wait", json={"minutes": 0})).status_code == 422
        marker = VIA_MCP.set(True)
        try:
            assert (await page.put(PATH, json={"sessions": ["Fresh"]})).status_code == 403
        finally:
            VIA_MCP.reset(marker)
    assert not [op for op in OPERATIONS if "personal-keepers" in str(op)]


async def test_untaken_personal_card_gives_one_line_with_the_oldest_title(sqlite_db, monkeypatch):
    monkeypatch.setattr(personal_watch, "utc_naive_now", lambda: DAY)
    await _card(sqlite_db)
    await _card(sqlite_db, "vera-inbox-8", timedelta(hours=3))
    await _card(sqlite_db, "vera-inbox-9", timedelta(minutes=5))
    await _card(sqlite_db, "work", timedelta(hours=3), project="Vera", personal=False)
    await personal_watch.check_personal()
    await personal_watch.check_personal()
    line, = await _lines(sqlite_db)
    assert line.startswith("Личных карточек без исполнителя: 2, дольше всех 3 ч")
    assert "причина: на связи нет сессии, которой можно отдать карточку" in line and "\n" not in line
    assert "vera-inbox" not in line and line.count("«") == 1


async def test_only_new_cards_speak_again_and_not_more_than_hourly(sqlite_db, monkeypatch):
    now = DAY
    monkeypatch.setattr(personal_watch, "utc_naive_now", lambda: now)
    await _card(sqlite_db)
    await personal_watch.check_personal()
    now = DAY + timedelta(hours=2)
    await personal_watch.check_personal()
    assert len(await _lines(sqlite_db)) == 1
    await _card(sqlite_db, "vera-inbox-8")
    await personal_watch.check_personal()
    assert len(await _lines(sqlite_db)) == 2
    await _card(sqlite_db, "vera-inbox-9")
    now += timedelta(minutes=30)
    await personal_watch.check_personal()
    assert len(await _lines(sqlite_db)) == 2


async def test_a_night_card_waits_for_the_morning(sqlite_db, monkeypatch):
    now = DAY - timedelta(hours=8)
    monkeypatch.setattr(personal_watch, "utc_naive_now", lambda: now)
    await _card(sqlite_db, age=timedelta(hours=9))
    await personal_watch.check_personal()
    assert not await _lines(sqlite_db)
    now = DAY
    await personal_watch.check_personal()
    assert len(await _lines(sqlite_db)) == 1


@pytest.mark.parametrize("over", [
    {"lease_holder": "dot", "lease_until": DAY + timedelta(hours=1)}, {"waiting_until": DAY + timedelta(hours=1)},
    {"waiting_decision_owner": "owner"}, {"status": "done"}, {"auto_pickup": False}])
async def test_a_card_that_does_not_wait_for_an_executor_is_not_counted(sqlite_db, over):
    await _card(sqlite_db, **over)
    async with sqlite_db() as db:
        assert not await personal_wait.untaken(db, "main", DAY)


async def test_a_silent_registration_gives_its_name_to_the_new_session(sqlite_db):
    old = await register_instance(principal="claude", session="Fresh", label="Fresh")
    with pytest.raises(RegistrationConflict):
        await register_instance(principal="claude", session="Fresh")
    await _silent(sqlite_db, old, timedelta(hours=25))
    new = await register_instance(principal="claude", session="fresh", label="Fresh")
    async with sqlite_db() as db:
        assert "session" not in (await db.get(Instance, old["instance_id"])).client_info
        assert (await db.get(Instance, new["instance_id"])).client_info["session"] == "fresh"
        freed, = await db.scalars(select(Item).where(Item.kind == NAME_FREED))
        assert freed.body["by"] == "silence" and freed.body["instance_id"] == old["instance_id"]


async def test_a_live_lease_keeps_the_name(sqlite_db):
    old = await register_instance(principal="claude", session="Fresh")
    await _silent(sqlite_db, old, timedelta(hours=25))
    row = task("work")
    row.lease_holder, row.holder_instance = "claude", old["instance_id"]
    row.lease_until = utc_naive_now() + timedelta(minutes=5)
    await add(sqlite_db, row)
    with pytest.raises(RegistrationConflict):
        await register_instance(principal="claude", session="Fresh")


@pytest.mark.parametrize("name", ["DOT", "dot-main"])
async def test_a_name_that_opens_personal_cards_never_passes_by_itself(sqlite_db, name):
    await personal_keepers.save_sessions(["dot-main"])
    old = await register_instance(principal="dot", session=name)
    await _silent(sqlite_db, old, timedelta(days=30))
    with pytest.raises(RegistrationConflict):
        await register_instance(principal="dot", session=name)
    async with sqlite_db() as db:
        assert await db.scalar(select(Task.task_id)) is None
