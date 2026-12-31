"""One message about cards that nobody takes. Real Room tables, no Telegram network."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_waiting as signal
from bot_telegram.owner_mail_worker import deliver_due
from sqlalchemy import select
from vera_shared.control import OFFICE_WAITING_SIGNAL
from vera_shared.db.models import AppControlRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import waiting_cards as cards_module
from vera_shared.office.waiting_cards import waiting_cards
from vera_shared.room.owner_block import SNOOZE_ACTION
from vera_shared.room.source_kind import SERVICE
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


async def _send(send, now):
    posted = await signal.post_waiting(now)
    await deliver_due(send, now)
    return posted


async def _waiting(sqlite_db):
    async with sqlite_db() as db:
        return {card.task_id: card for card in (await waiting_cards(db, "main", NOW))[0]}


async def test_old_cards_make_one_message_after_the_first_pause(sqlite_db):
    private = _card("p", project="family", title="Секретный подарок")
    await _add(sqlite_db, *[_card(f"c{n}") for n in range(7)], private, started=False)
    send = AsyncMock(return_value=11)
    assert not await _send(send, NOW - 2 * HOUR)
    assert not await _send(send, NOW - HOUR)
    assert not await _send(send, NOW)
    assert await _send(send, NOW + signal.GRACE)
    html, plain = send.await_args.args
    assert "Офиса: 7" in plain and plain.count("•") == 5 and "Ещё задач: 2" in plain
    assert "ичных" not in plain and "подарок" not in html + plain  # they have their own line
    assert '<a href="https://my.zapleo.com/#task:main:c0">Задача c0</a>' in html
    assert not await _send(send, NOW + 3 * HOUR)
    send.assert_awaited_once()


async def test_card_is_announced_again_only_after_it_was_taken_and_came_back(sqlite_db):
    await _add(sqlite_db, _card("c"))
    send = AsyncMock(return_value=11)
    assert not await _send(send, NOW)
    assert await _send(send, NOW + signal.GRACE)
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "c"))).fencing_token = 1
        db.add(_event("c", "released", hours=-1))
    assert not await _send(send, NOW + 4 * HOUR)
    assert not await _send(send, NOW + 5 * HOUR)
    assert await _send(send, NOW + 5 * HOUR + signal.GRACE)


@pytest.mark.parametrize("held", [
    {"status": "blocked"}, {"auto_pickup": False}, {"waiting_until": NOW + HOUR},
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
    assert next(iter(found)) == "urgent" and set(found) == {"urgent", "old", "named"}
    assert found["old"].reason == "нет свободного исполнителя" and found["old"].since == NOW - 9 * HOUR
    assert "Fresh" in found["named"].reason


async def test_answered_question_without_an_executor_is_announced(sqlite_db):
    card = _card("c", hours=9, status="blocked", auto_pickup=False)
    question = RoomTaskQuestionRow(room="main", task_id="c", asked_by="dot", question="?", status="answered",
                                   asked_at=NOW - 8 * HOUR)
    await _add(sqlite_db, card, question, _event("c", "answered", hours=5), _card("other", hours=9, status="blocked"))
    found = await _waiting(sqlite_db)
    assert list(found) == ["c"] and found["c"].reason.startswith("вы ответили")
    async with sqlite_db() as db:
        db.add(RoomTaskQuestionRow(room="main", task_id="c", asked_by="dot", question="ещё?", status="open"))
    assert not await _waiting(sqlite_db)


async def test_an_answer_of_pm_is_not_shown_as_yours(sqlite_db):
    question = RoomTaskQuestionRow(qid=7, room="main", task_id="c", asked_by="dot", question="?", status="answered",
                                   asked_at=NOW - 8 * HOUR)
    answer = RoomTaskAnswerRow(qid=7, text="ДД.ММ", answered_by="pm", answered_at=NOW - 5 * HOUR)
    await _add(sqlite_db, _card("c", hours=9, status="blocked", auto_pickup=False), question, answer,
               _event("c", "answered", hours=5))
    assert (await _waiting(sqlite_db))["c"].reason.startswith("PM ответил")


async def test_owner_sees_what_a_card_is_about_and_private_projects_stay_in_office(sqlite_db):
    await _add(sqlite_db, _card("vera-inbox-7", title="Счёт от Марии"), _card("help-vc-1", title="Код входа 483920"),
               _card("pc", title="Тайный бриф", project="dot-pc"))
    send = AsyncMock(return_value=11)
    assert not await _send(send, NOW)
    assert await _send(send, NOW + signal.GRACE)
    html, plain = send.await_args.args
    assert "Тайный" not in html + plain and "Офиса: 2" in plain
    assert "Счёт от Марии" in plain and "483920" not in html + plain and "текст не показан" in plain


async def test_pass_is_bounded_and_goes_on_from_the_same_place(sqlite_db, monkeypatch):
    monkeypatch.setattr(cards_module, "PER_PASS", 2)
    held = [_card(key, depends_on=["z"]) for key in ("a", "b")]
    await _add(sqlite_db, *held, _card("c"), _card("z", hours=0))
    send = AsyncMock(return_value=11)
    assert not await _send(send, NOW)
    assert not await _send(send, NOW)
    assert not await _send(send, NOW + signal.GRACE)  # first page still held
    assert await _send(send, NOW + signal.GRACE + timedelta(minutes=5))
    # An announced card takes no place in the next pass.
    async with sqlite_db() as db:
        assert await waiting_cards(db, "main", NOW, told={"a": 0, "b": 0, "c": 0}) == ([], "")


async def test_restart_between_the_mark_and_the_send_loses_and_repeats_nothing(sqlite_db):
    await _add(sqlite_db, _card("c"))
    assert not await signal.post_waiting(NOW)
    assert await signal.post_waiting(NOW + signal.GRACE)
    assert not await signal.post_waiting(NOW + 3 * HOUR)
    send = AsyncMock(return_value=11)
    assert await deliver_due(send, NOW + 3 * HOUR) == 1 and not await deliver_due(send, NOW + 3 * HOUR)


async def test_list_has_its_hours_its_pause_and_its_switch(sqlite_db):
    await _add(sqlite_db, _card("c"), _card("d", hours=3))
    send = AsyncMock(return_value=11)
    assert not await _send(send, NOW - 10 * HOUR) and not await _send(send, NOW + 11 * HOUR)  # 02:00, 23:00
    assert not await _send(send, NOW)
    assert await _send(send, NOW + signal.GRACE)
    assert not await _send(send, NOW + 1.5 * HOUR)
    async with sqlite_db() as db:
        db.add(AppControlRow(key=OFFICE_WAITING_SIGNAL, value="0"))
    assert not await _send(send, NOW + 3 * HOUR)
    async with sqlite_db() as db:
        (await db.get(AppControlRow, OFFICE_WAITING_SIGNAL)).value = "1"
    assert not await _send(send, NOW + 3 * HOUR)
    assert await _send(send, NOW + 3 * HOUR + signal.GRACE)
    assert "Офиса: 1" in send.await_args.args[1]


async def test_self_pickup_card_is_announced_once_after_fifteen_minutes(sqlite_db):
    await _add(sqlite_db, _card("new", hours=0.2, project="muai"), _card("old", hours=0.3, project="muai"),
               _card("named", hours=0.3, project="muai", auto_pickup=False, responsible="Acer_Panel"),
               _card("other", hours=3))
    send = AsyncMock(return_value=11)
    assert not await _send(send, NOW)
    assert not await _send(send, NOW + timedelta(minutes=10))
    assert await _send(send, NOW + signal.GRACE)
    assert set((await _state(sqlite_db))["cards"]) == {"old", "named"}
    assert await _send(send, NOW + signal.GRACE + timedelta(minutes=10))
    assert set((await _state(sqlite_db))["cards"]) == {"old", "named", "new"}
    assert not await _send(send, NOW + HOUR)
    assert send.await_count == 2


async def test_expired_external_waits_remind_the_room_without_hiding_named_work(sqlite_db):
    def event(key, kind, hours, fence, **data):
        agent = "watchdog" if kind == "watchdog_action" else "dot"
        return RoomTaskEventRow(room="main", task_id=key, kind=kind, at=NOW - hours * HOUR,
                                agent=agent, source_kind=SERVICE, fencing_token=fence, data=data)

    await _add(sqlite_db,
               _card("named", project="muai", auto_pickup=False, responsible="Acer_Panel"),
               _card("batch", project="muai", auto_pickup=False, responsible="PM", fencing_token=6),
               _card("pult", project="muai", auto_pickup=False, responsible="Aser", fencing_token=2),
               _card("capacity", project="muai", auto_pickup=False, responsible="PM", fencing_token=12),
               event("batch", "metadata_updated", 3.1, 6, auto_pickup=False),
               event("batch", "waiting", 3, 6, until_seconds=1800),
               event("batch", "watchdog_action", 2, 6,
                     action="pm_requeue", auto_pickup=False),
               event("pult", "waiting", 3, 1, until_seconds=1800, decision_owner="Aib"),
               event("pult", "rebind", 2.8, 2, mode="rebind"),
               event("pult", "watchdog_action", 2, 2,
                     action="pm_requeue", auto_pickup=False),
               event("capacity", "waiting", 3, 12, until_seconds=1800, decision_owner="Dispatcher"),
               event("capacity", "watchdog_action", 2, 12,
                     action="pm_requeue", auto_pickup=False))
    send = AsyncMock(return_value=11)
    assert not await _send(send, NOW)
    assert await _send(send, NOW + signal.GRACE)
    assert "Офиса: 1" in send.await_args.args[1] and "named" in send.await_args.args[1]
    assert not await _send(send, NOW + HOUR)
    async with sqlite_db() as db:
        messages = await db.scalars(select(RoomMessageRow).where(RoomMessageRow.message_id.like("office-external-wait:%")))
        assert sorted((m.task_id, m.to_agent) for m in messages) == [
            ("batch", "PM"), ("capacity", "Dispatcher"), ("pult", "Aib")]
        db.add(event("capacity", "metadata_updated", -1, 12,
                     before={"responsible": "PM"}, after={"responsible": "Executor"}))
        (await db.get(RoomTaskRow, ("main", "capacity"))).responsible = "Executor"
    assert not await _send(send, NOW + 4 * HOUR)
    assert await _send(send, NOW + 4 * HOUR + signal.GRACE)
    assert "Офиса: 1" in send.await_args.args[1] and "capacity" in send.await_args.args[1]


async def test_lease_expiry_does_not_inherit_external_wait_from_previous_claim(sqlite_db):
    for key, fence in (("external", 1), ("fresh", 2), ("early", 1)):
        events = [
            RoomTaskEventRow(room="main", task_id=key, kind="waiting", at=NOW - 3 * HOUR,
                             agent="dot", fencing_token=1,
                             data={"until_seconds": 14400 if key == "early" else 1800,
                                   "decision_owner": "Dispatcher"}),
            RoomTaskEventRow(room="main", task_id=key, kind="lease_expired", at=NOW - HOUR,
                             source_kind=SERVICE, fencing_token=fence,
                             data={"freed": True, "left_by": "dot"}),
        ]
        if key == "fresh":
            events.insert(1, RoomTaskEventRow(room="main", task_id=key, kind="claimed", at=NOW - 2 * HOUR,
                                             agent="dot", fencing_token=2))
        await _add(sqlite_db, _card(key, project="muai", auto_pickup=False,
                                   responsible="Acer_Panel", fencing_token=fence), *events,
                   started=key == "external")
    send = AsyncMock(return_value=11)
    assert not await _send(send, NOW)
    assert await _send(send, NOW + signal.GRACE)
    assert "Офиса: 1" in send.await_args.args[1] and "fresh" in send.await_args.args[1]
    async with sqlite_db() as db:
        room = await db.scalar(select(RoomMessageRow).where(RoomMessageRow.message_id.like("office-external-wait:%")))
        assert (room.task_id, room.to_agent) == ("external", "Dispatcher")
    assert not await _send(send, NOW + HOUR)
    async with sqlite_db() as db:
        tasks = await db.scalars(select(RoomMessageRow.task_id).where(RoomMessageRow.message_id.like("office-external-wait:%")))
        assert sorted(tasks) == ["early", "external"]


async def test_brief_returns_of_a_server_executor_are_not_announced_again(sqlite_db):
    await _add(sqlite_db, _card("c", project="muai", fencing_token=2),
               RoomTaskEventRow(room="main", task_id="c", kind="claimed", at=NOW - 2 * HOUR,
                                fencing_token=2, data={}))
    async with sqlite_db() as db:
        assert (await waiting_cards(db, "main", NOW, told={"c": 1}))[0]
        db.add(RoomTaskEventRow(room="main", task_id="c", kind="watchdog_action", at=NOW - 2 * HOUR,
                                fencing_token=2, data={"action": "broker_returned", "code": "busy"}))
        await db.flush()
        assert not (await waiting_cards(db, "main", NOW, told={"c": 1}))[0]


async def test_review_first_and_recheck_before_telegram(sqlite_db):
    await _add(sqlite_db, _card("take"), _card("pause"), _card("done"), _card("free"),
               _card("secret", project="family"))
    send = AsyncMock()
    assert not await _send(send, NOW)
    assert not await _send(send, NOW + signal.GRACE - timedelta(seconds=1))
    send.assert_not_awaited()
    async with sqlite_db() as db:
        requests = (await db.scalars(select(RoomMessageRow))).all()
        assert sorted((m.task_id, m.to_agent, m.status) for m in requests) == [
            (key, who, "request") for key in ("done", "free", "pause", "take")
            for who in ("claude-duet", "dot")]
        taken = await db.get(RoomTaskRow, ("main", "take"))
        taken.lease_holder, taken.lease_until = "codex", NOW + HOUR
        db.add(_event("pause", "paused", hours=-0.1, by="owner"))
        (await db.get(RoomTaskRow, ("main", "done"))).status = "done"
    send.return_value = 42
    assert await _send(send, NOW + signal.GRACE)
    plain = send.await_args.args[1]
    assert "Офиса: 1" in plain and "Задача free" in plain
    assert not await _send(send, NOW + signal.GRACE + timedelta(minutes=5))
    send.assert_awaited_once()


async def test_failed_second_request_rolls_back_both(sqlite_db, monkeypatch):
    await _add(sqlite_db, _card("retry"))
    original = signal.add_message

    async def fail_second(db, **kwargs):
        if kwargs["to_agent"] == "claude-duet":
            raise RuntimeError("offline")
        return await original(db, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(signal, "add_message", fail_second)
        with pytest.raises(RuntimeError, match="offline"):
            await signal.post_waiting(NOW)
    async with sqlite_db() as db:
        assert not await db.scalar(select(RoomMessageRow.id))
    assert not await signal.post_waiting(NOW + HOUR)
    async with sqlite_db() as db:
        assert len((await db.scalars(select(RoomMessageRow))).all()) == 2
