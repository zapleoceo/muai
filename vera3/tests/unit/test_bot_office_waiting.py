"""One message about cards that nobody takes. Real Room tables, no Telegram network."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from bot_telegram import office_waiting as signal
from vera_shared.control import OFFICE_WAITING_SIGNAL
from vera_shared.db.models import AppControlRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskQuestionRow, RoomTaskRow
from vera_shared.office.waiting_cards import waiting_cards
from vera_shared.room.owner_block import SNOOZE_ACTION
from vera_shared.room.task_fields import ASSIGNED

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 22, 5, 0)  # noon for the owner
HOUR = timedelta(hours=1)


def _card(key, *, hours=5, **kw):
    fields = {"title": f"Задача {key}", "project": "Vera", "priority": 2, "auto_pickup": True,
              "status": "open"} | kw
    return RoomTaskRow(room="main", task_id=key, created_by="dot",
                       created_at=NOW - hours * HOUR, updated_at=NOW, **fields)


def _event(key, kind, *, hours, **data):
    return RoomTaskEventRow(room="main", task_id=key, kind=kind, at=NOW - hours * HOUR, data=data)


async def _add(sqlite_db, *rows, started=True):
    async with sqlite_db() as db:
        db.add_all(rows)
        if started:
            db.add(Item(kind=signal.KIND, id="main", body={
                "state": "started", "at": (NOW - 3 * HOUR).isoformat(), "cards": {}}))


async def _state(sqlite_db):
    async with sqlite_db() as db:
        return (await db.get(Item, (signal.KIND, "main"))).body


async def _waiting(sqlite_db):
    async with sqlite_db() as db:
        return {card.task_id: card for card in await waiting_cards(db, "main", NOW)}


async def test_old_cards_make_one_message_after_the_first_pause(sqlite_db):
    private = _card("p", project="family", title="Секретный подарок")
    await _add(sqlite_db, *[_card(f"c{n}") for n in range(7)], private, started=False)
    send = AsyncMock(return_value=11)
    assert not await signal.send_waiting(send, NOW - 2 * HOUR)
    assert not await signal.send_waiting(send, NOW - HOUR)
    assert await signal.send_waiting(send, NOW)
    html, plain = send.await_args.args
    assert "Офиса: 8" in plain and plain.count("•") == 5 and "Ещё задач: 2" in plain
    assert "Личных и семейных: 1" in plain and "подарок" not in html + plain
    assert '<a href="https://my.zapleo.com/#task:main:c0">Задача c0</a>' in html
    assert not await signal.send_waiting(send, NOW + 3 * HOUR)
    send.assert_awaited_once()
    assert (await _state(sqlite_db))["message_id"] == 11


async def test_card_is_announced_again_only_after_it_was_taken_and_came_back(sqlite_db):
    await _add(sqlite_db, _card("c"))
    send = AsyncMock(return_value=11)
    assert await signal.send_waiting(send, NOW)
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "c"))).fencing_token = 1
        db.add(_event("c", "released", hours=-1))
    assert not await signal.send_waiting(send, NOW + 4 * HOUR)
    assert await signal.send_waiting(send, NOW + 5 * HOUR)


@pytest.mark.parametrize("held", [
    {"status": "blocked"}, {"auto_pickup": False}, {"waiting_until": NOW + HOUR}, {"recovery_hold": True},
    {"waiting_decision_owner": "owner"}, {"pending_handoff_to": "claude"}, {"depends_on": ["other"]},
    {"lease_holder": "claude", "lease_until": NOW + HOUR}, {"refs": [{"kind": "jira", "ref": "ABC-1"}]},
    {"hours": 3}, {"hours": 0.5, "priority": 1},
])
async def test_card_that_waits_for_something_else_is_left_out(sqlite_db, held):
    await _add(sqlite_db, _card("c", **held), _card("other", hours=0))
    assert not await _waiting(sqlite_db)


@pytest.mark.parametrize("hold", ["paused", "snoozed", "question"])
async def test_owner_hold_is_left_out(sqlite_db, hold):
    row = {"paused": _event("c", "paused", hours=4, by="owner"),
           "snoozed": _event("c", "watchdog_action", hours=4, action=SNOOZE_ACTION, until=(NOW + HOUR).isoformat()),
           "question": RoomTaskQuestionRow(room="main", task_id="c", asked_by="dot", question="?", status="open",
                                           asked_at=NOW - 4 * HOUR)}[hold]
    await _add(sqlite_db, _card("c"), row)
    assert not await _waiting(sqlite_db)


async def test_wait_starts_when_the_card_becomes_available(sqlite_db):
    ticket = Item(kind="inbox_delivery", id="t", body={
        "room": "main", "task": "old", "state": "waiting_executor", "at": "2026-12-22T00:00:00"})
    await _add(sqlite_db, _card("old", hours=9), _event("old", "metadata_updated", hours=0), ticket,
               _card("back", hours=9), _event("back", "released", hours=2),
               _card("urgent", hours=2, priority=1), _card("done", hours=9, auto_pickup=False),
               _card("next", hours=9, depends_on=["done"]), _event("done", "done", hours=1),
               _card("named", hours=9, auto_pickup=False, responsible="Fresh", waiting_reason=ASSIGNED))
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "done"))).status = "done"
    found = await _waiting(sqlite_db)
    assert list(found)[0] == "urgent" and set(found) == {"urgent", "old", "named"}
    assert found["old"].reason == "нет свободного исполнителя" and found["old"].since == NOW - 9 * HOUR
    assert "Fresh" in found["named"].reason


async def test_unknown_delivery_is_not_repeated_and_a_refused_one_is(sqlite_db):
    await _add(sqlite_db, _card("c"))
    send = AsyncMock(side_effect=[TelegramForbiddenError(method=None, message="no"), TimeoutError()])
    assert await signal.send_waiting(send, NOW)
    assert (await _state(sqlite_db))["state"] == "rejected"
    assert not await signal.send_waiting(send, NOW)
    assert await signal.send_waiting(send, NOW + timedelta(minutes=2))
    assert (await _state(sqlite_db))["state"] == "unknown"
    assert not await signal.send_waiting(send, NOW + 5 * HOUR)
    assert send.await_count == 2


async def test_crash_between_claim_and_receipt_does_not_send_twice(sqlite_db):
    await _add(sqlite_db, _card("c"))
    assert await signal._claim(NOW)
    assert not await signal._claim(NOW + 3 * HOUR)


async def test_night_pause_and_switch_keep_silent(sqlite_db):
    await _add(sqlite_db, _card("c"), _card("d", hours=3))
    send = AsyncMock(return_value=11)
    assert not await signal.send_waiting(send, NOW + 11 * HOUR)
    assert await signal.send_waiting(send, NOW)
    assert not await signal.send_waiting(send, NOW + 1.5 * HOUR)
    async with sqlite_db() as db:
        db.add(AppControlRow(key=OFFICE_WAITING_SIGNAL, value="0"))
    assert not await signal.send_waiting(send, NOW + 3 * HOUR)
    async with sqlite_db() as db:
        (await db.get(AppControlRow, OFFICE_WAITING_SIGNAL)).value = "1"
    assert await signal.send_waiting(send, NOW + 3 * HOUR)
    assert "Офиса: 1" in send.await_args.args[1]
