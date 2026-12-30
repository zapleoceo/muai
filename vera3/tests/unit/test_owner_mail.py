"""When the owner gets a message of the bot, and that a restart or a refusal neither loses nor repeats it."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import GetUpdates, SendMessage
from bot_telegram import office_closures as view
from bot_telegram import office_followup
from bot_telegram.owner_mail_worker import SharedPause, deliver_due
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import OwnerActionRow
from vera_shared.db.models_room import (
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.inbox import alarm
from vera_shared.inbox.owner_actions import RETRO_SOURCE
from vera_shared.office import owner_task
from vera_shared.office.intake_common import office_room
from vera_shared.owner_mail import box, policy
from vera_shared.owner_mail.policy import OUTCOMES, Outcome, Topic
from vera_shared.room import office_closures
from vera_shared.room.office_closures import plain_title
from vera_shared.voice_help.chat_echo import VERA_BOT
from vera_shared.voice_help.send_policy import (
    CLAIM_TIMEOUT,
    MAX_RESULT_AGE,
    REPEAT_AFTER,
    REPEAT_NOTE,
)

DAY = datetime(2026, 12, 25, 5)  # noon for the owner
NIGHT = datetime(2026, 12, 25, 16)  # 23:00 for the owner
LATE_NIGHT = datetime(2026, 12, 25, 19)  # 02:00 for the owner
MORNING = datetime(2026, 12, 26, 1)  # 08:00 for the owner
DIGESTS = [Topic.WAITING_CARDS, Topic.PERSONAL_WAIT, Topic.INCOMING_DIGEST]


async def post(key, topic=Topic.ORDER_DONE, now=DAY, **extra):
    async with get_session() as db:
        return await box.post(db, key, topic, f"<b>{key}</b>", now, **extra)


async def body(key):
    async with get_session() as db:
        return (await db.get(Item, (box.KIND, key))).body


def test_every_topic_has_an_outcome():
    assert set(OUTCOMES) == set(Topic) and set(OUTCOMES.values()) == set(Outcome)


@pytest.mark.asyncio
@pytest.mark.parametrize("now", [LATE_NIGHT, NIGHT])
@pytest.mark.parametrize("topic", [topic for topic in Topic if OUTCOMES[topic] in (Outcome.FIRST, Outcome.NOW)])
async def test_personal_mail_of_every_topic_goes_at_any_hour_once(sqlite_db, topic, now):
    await post("k", topic, now)
    send = AsyncMock(return_value=1)
    assert await deliver_due(send, now) == 1 and await deliver_due(send, now) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", DIGESTS)
async def test_refused_digest_is_repeated_only_in_its_hours(sqlite_db, topic):
    before = datetime(2026, 12, 25, 14, 59)  # 21:59 for the owner
    await post("digest", topic, before)
    refuse = AsyncMock(side_effect=TelegramBadRequest(method=None, message="synthetic"))
    await deliver_due(refuse, before)
    await post("alarm", Topic.ALARM, NIGHT)
    send = AsyncMock(side_effect=[1, 2])
    for now in (before + timedelta(minutes=21), NIGHT, LATE_NIGHT, MORNING - timedelta(seconds=1)):
        await deliver_due(send, now)
    assert refuse.await_count == 1 and [call.args[1] for call in send.await_args_list] == ["alarm"]
    assert await deliver_due(send, MORNING) == 1 and await deliver_due(send, MORNING) == 0


@pytest.mark.parametrize("utc, open_", [
    (datetime(2026, 12, 25, 14, 59, 59), True), (datetime(2026, 12, 25, 15), False),
    (datetime(2026, 12, 26, 0, 59, 59), False), (MORNING, True)])
def test_digests_are_made_from_8_to_22(utc, open_):
    assert policy.digest_time(utc) is open_


def test_digest_border_is_the_last_morning():
    yesterday = MORNING - timedelta(days=1)
    assert [policy.last_morning(at) for at in (DAY, NIGHT, MORNING - timedelta(seconds=1), MORNING)] == [
        yesterday, yesterday, yesterday, MORNING]


@pytest.mark.asyncio
async def test_urgent_mail_goes_before_what_waited_longer(sqlite_db):
    await post("done")
    await post("alarm", Topic.ALARM, DAY + timedelta(minutes=1))
    send = AsyncMock(side_effect=[1, 2])
    await deliver_due(send, DAY + timedelta(minutes=1))
    assert [call.args[1] for call in send.await_args_list] == ["alarm", "done"]


@pytest.mark.asyncio
async def test_one_key_is_one_message_and_the_text_is_forgotten(sqlite_db):
    assert await post("k") and not await post("k")
    send = AsyncMock(return_value=77)
    assert await deliver_due(send, DAY) == 1 and await deliver_due(send, DAY) == 0
    assert not await post("k") and await deliver_due(send, DAY) == 0
    saved = await body("k")
    assert (saved["state"], saved["message_id"]) == ("sent", 77) and not {"html", "plain"} & set(saved)
    await box.forget_old(DAY + box.KEEP)
    assert await body("k")
    await box.forget_old(DAY + box.KEEP + timedelta(seconds=1))
    async with get_session() as db:
        assert await db.get(Item, (box.KIND, "k")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("seen, sent", [(0, 1), (1, 0)])
async def test_bot_stopped_while_sending(sqlite_db, monkeypatch, seen, sent):
    """The chat decides: a message that is there is not sent again, a missing one is repeated once with a note."""
    await post("k")
    assert await box.claim(DAY)
    monkeypatch.setattr(box, "times_shown", AsyncMock(return_value=seen))
    send = AsyncMock(return_value=78)
    assert await deliver_due(send, DAY + timedelta(minutes=1)) == 0
    for _ in range(2):
        await deliver_due(send, DAY + CLAIM_TIMEOUT)
    assert send.await_count == sent and (await body("k"))["state"] == "sent"
    if sent:
        assert send.await_args.args == (f"{REPEAT_NOTE}<b>k</b>", f"{REPEAT_NOTE}k")


@pytest.mark.asyncio
async def test_lost_answer_of_telegram_is_repeated_once(sqlite_db):
    await post("k")
    send = AsyncMock(side_effect=TimeoutError())
    for step in range(5):
        await deliver_due(send, DAY + step * REPEAT_AFTER)
    assert send.await_count == 2 and (await body("k"))["state"] == "unknown" and "reason" in await body("k")


@pytest.mark.asyncio
async def test_alarm_survives_a_lost_connection_and_is_repeated_hourly(sqlite_db):
    await post("alarm", Topic.ALARM)
    lost, tries = AsyncMock(side_effect=TimeoutError()), []
    for minute in range(185):
        await deliver_due(lost, DAY + timedelta(minutes=minute))
        tries.append(lost.await_count)
    assert (tries[0], tries[5], tries[60], tries[184]) == (1, 2, 2, 5)
    send = AsyncMock(return_value=9)
    assert await deliver_due(send, DAY + timedelta(hours=30)) == 1
    assert (await body("alarm"))["state"] == "sent"


@pytest.mark.asyncio
async def test_alarm_seen_in_the_chat_is_not_repeated_again(sqlite_db, monkeypatch):
    await post("alarm", Topic.ALARM)
    lost = AsyncMock(side_effect=TimeoutError())
    for minute in range(3):
        await deliver_due(lost, DAY + timedelta(minutes=minute))
    seen = AsyncMock(return_value=1)
    monkeypatch.setattr(box, "times_shown", seen)
    await deliver_due(lost, DAY + timedelta(hours=2))
    assert (await body("alarm"))["state"] == "sent" and lost.await_count == 2
    assert seen.await_args.args[0] == DAY and f"{REPEAT_NOTE}alarm" in seen.await_args.args


async def _in_chat(number, at):
    async with get_session() as db:
        db.add(EventRow(source="telegram", source_event_id=f"tg:1:{number}", occurred_at=at,
                        content_text="Author: Vera\n---\nТревога", metadata_={
                            "direction": "received", "chat_kind": "private", "msg_id": number,
                            "sender_username": VERA_BOT}))


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", [False, True])
async def test_one_message_in_the_chat_confirms_one_of_two_equal_alarms(sqlite_db, monkeypatch, receipt):
    """The chat numbers its messages differently from the receipts of the bot, so the numbers never match."""
    monkeypatch.delenv("TELEGRAM_BOT_USERNAME", raising=False)
    async with get_session() as db:
        for key in ("first", "second"):
            await box.post(db, key, Topic.ALARM, "<b>Тревога</b>", DAY, plain=f"Тревога {key}")
    await deliver_due(AsyncMock(side_effect=[7 if receipt else TimeoutError(), TimeoutError()]), DAY)
    await _in_chat(90210, DAY + timedelta(seconds=1))
    send = AsyncMock(side_effect=TimeoutError())
    await deliver_due(send, DAY + REPEAT_AFTER)
    assert sorted([(await body(key))["state"] for key in ("first", "second")]) == ["sent", "unknown"]
    assert send.await_count == 1
    await _in_chat(90211, DAY + REPEAT_AFTER)
    await deliver_due(send, DAY + 2 * REPEAT_AFTER + box.ALARM_EVERY)
    assert {(await body(key))["state"] for key in ("first", "second")} == {"sent"} and send.await_count == 1


@pytest.mark.asyncio
async def test_refusal_of_one_message_does_not_hold_the_others(sqlite_db):
    await post("bad")
    await post("good", now=DAY + timedelta(seconds=1))
    refused = TelegramBadRequest(method=None, message="synthetic")
    send = AsyncMock(side_effect=[refused, 5, refused])
    now = DAY + timedelta(seconds=1)
    assert await deliver_due(send, now) == 1
    assert ((await body("bad"))["state"], (await body("good"))["state"]) == ("rejected", "sent")
    assert await deliver_due(send, now) == 0 and send.await_count == 2
    late = DAY + MAX_RESULT_AGE + timedelta(seconds=1)
    assert await deliver_due(send, late) == 0
    assert (await body("bad"))["state"] == "failed" and "reason" in await body("bad")


@pytest.mark.asyncio
async def test_failed_recovery_does_not_hold_the_alarm(sqlite_db, monkeypatch):
    await post("alarm", Topic.ALARM, NIGHT)
    monkeypatch.setattr(box, "settle_unclear", AsyncMock(side_effect=RuntimeError))
    assert await deliver_due(AsyncMock(return_value=1), NIGHT) == 1


@pytest.mark.asyncio
async def test_429_stops_every_sender_until_the_pause_is_over(sqlite_db):
    now = DAY
    pause = SharedPause(lambda: now)
    telegram = AsyncMock(side_effect=[TelegramRetryAfter(method=None, message="busy", retry_after=40), 5, 6])

    async def send(_html, plain):
        return await pause(telegram, None, SendMessage(chat_id=1, text=plain))

    await post("a")
    await post("b")
    assert await deliver_due(send, now) == 0 and telegram.await_count == 1
    now += timedelta(seconds=39)
    with pytest.raises(TelegramRetryAfter):
        await send("", "another sender")
    assert telegram.await_count == 1
    now += timedelta(seconds=1)
    assert await deliver_due(send, now) == 2 and telegram.await_count == 3


@pytest.mark.asyncio
async def test_pause_does_not_stop_the_reading_of_updates():
    pause = SharedPause(lambda: DAY)
    pause.until = DAY + timedelta(minutes=1)
    assert await pause(AsyncMock(return_value=[]), None, GetUpdates()) == []


@pytest.mark.asyncio
async def test_reply_to_a_report_finds_its_card(sqlite_db):
    await post("closure:9", task_id="card")
    await deliver_due(AsyncMock(return_value=77), DAY)
    async with get_session() as db:
        assert await office_followup._notice(db, 77) == "card" and await office_followup._notice(db, 78) is None


@pytest.mark.parametrize("title, words", [
    ("F5: понимание транзакций", "понимание транзакций"), ("PRM-15 · почта владельца", "почта владельца"),
    ("[R3] развитие Пульта", "развитие Пульта"), ("Оплатить счёт · №48211", "Оплатить счёт"),
    ("Вера · подключить поиск", "Вера · подключить поиск"), ("A4 бумага", "A4 бумага"), ("F5:", "F5:")])
def test_title_without_inner_labels(title, words):
    assert plain_title(RoomTaskRow(task_id="t", title=title, project="Vera", refs=[])) == words


def test_private_card_is_named_to_the_owner_without_codes():
    assert plain_title(RoomTaskRow(task_id="t", title="Подарок", project="family", refs=[])) == "Подарок"
    card = RoomTaskRow(task_id="t", title="Код входа 483920", project="family", refs=[])
    assert "483920" not in plain_title(card)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pending", "rejected", "sending", "unknown"])
async def test_closure_digest_silent_even_if_queued_before_upgrade(sqlite_db, state):
    assert not await post("disabled", Topic.CLOSURE)
    await post("digest:1", Topic.INCOMING_DIGEST)
    async with get_session() as db:
        old = await db.get(Item, (box.KIND, "digest:1"))
        old.body = {**old.body, "topic": "closure", "state": state, "claimed_at": NIGHT.isoformat(),
                    "retry_at": NIGHT.isoformat(), "repeat_at": NIGHT.isoformat()}
    await post("direct")
    send = AsyncMock(return_value=1)
    await box.settle_unclear(MORNING)
    assert await deliver_due(send, MORNING) == 1
    assert send.await_args.args[1] == "direct"
    await office_closures.mark_started(MORNING)
    assert (await body("digest:1"))["state"] == "dropped"


@pytest.mark.asyncio
async def test_failed_step_of_closures_does_not_stop_the_others(monkeypatch):
    steps = {name: AsyncMock(return_value=0) for name in ("post_failures", "sort_closures")}
    steps["post_failures"].side_effect = RuntimeError
    for name, step in steps.items():
        monkeypatch.setattr(office_closures, name, step)
    await view.pass_once(datetime(2026, 1, 1), DAY)
    assert all(step.await_count == 1 for step in steps.values())


@pytest.mark.asyncio
async def test_failure_of_an_order_of_the_owner_is_told_at_night_once(sqlite_db, monkeypatch):
    async def words(_db, task):
        return "просьба" if task.task_id.startswith("own") else None

    monkeypatch.setattr(office_closures, "owner_words", words)
    assert owner_task.OWNER == "owner"
    at = NIGHT - timedelta(minutes=1)

    def failed(key, kind="blocked", agent="claude"):
        return RoomTaskEventRow(room="main", task_id=key, kind=kind, agent=agent, at=at, data={})

    async with get_session() as db:
        db.add_all([RoomTaskRow(room="main", task_id=key, title=f"Заказ {key}", created_by="office_dashboard",
                                project="Vera", created_at=at, updated_at=at,
                                status="cancelled" if key in ("own-2", "own-3") else "blocked",
                                note="Не получен документ" if key == "own-1" else None)
                    for key in ("own-old", "own-1", "own-2", "own-3", "own-asked", "agent-1", "help-vc")])
        db.add(RoomTaskQuestionRow(room="main", task_id="own-asked", asked_by="claude", question="?", status="open"))
        db.add(failed("own-old"))
    assert await office_closures.post_failures(NIGHT, view.failed_html) == 0
    async with get_session() as db:
        db.add_all([failed("own-1"), failed("own-2", "cancelled"), failed("own-3", "cancelled", "owner"),
                    failed("own-asked"), failed("agent-1"), failed("help-vc")])
    assert await office_closures.post_failures(NIGHT, view.failed_html) == 2
    assert await office_closures.post_failures(NIGHT, view.failed_html) == 0
    send = AsyncMock(side_effect=[1, 2])
    assert await deliver_due(send, NIGHT) == 2
    first, second = (call.args[0] for call in send.await_args_list)
    assert "остановилось" in first and "Заказ own-1" in first and "#task:main:own-1" in first
    assert "Не получен документ" in first
    assert "отменено" in second and "Заказ own-2" in second


@pytest.mark.asyncio
async def test_start_mark_is_written_once(sqlite_db):
    for now in (DAY, NIGHT):
        await office_closures.mark_started(now)
    async with get_session() as db:
        assert (await db.get(Item, (office_closures.MARK, "started"))).body == {"at": DAY.isoformat()}


@pytest.mark.asyncio
async def test_the_bot_sends_mail_without_link_previews(monkeypatch):
    from bot_telegram import bot

    api = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=5)))
    monkeypatch.setattr(bot, "bot", api)
    assert await bot.send_to_owner("<b>x</b>", "x", preview=False) == 5
    options = api.send_message.await_args.kwargs
    assert options["link_preview_options"].is_disabled and "reply_markup" not in options


@pytest.mark.asyncio
async def test_failure_committed_after_its_younger_neighbour_is_not_lost(sqlite_db, monkeypatch):
    monkeypatch.setattr(office_closures, "owner_words", AsyncMock(return_value="просьба"))
    async with get_session() as db:
        db.add_all([RoomTaskRow(room="main", task_id=key, title=key, created_by="office_dashboard", project="Vera", status="blocked")
                    for key in ("slow", "quick")])
    assert await office_closures.post_failures(DAY, view.failed_html) == 0
    # The slow transaction took number 1 half an hour before the quick one took number 2 and was committed.
    for number, key, minutes in ((2, "quick", 0), (1, "slow", -30)):
        async with get_session() as db:
            db.add(RoomTaskEventRow(id=number, room="main", task_id=key, kind="blocked", agent="claude",
                                    at=DAY + timedelta(minutes=minutes), data={}))
        assert await office_closures.post_failures(DAY + timedelta(minutes=1), view.failed_html) == 1
    for later in (DAY + timedelta(minutes=2), DAY + 2 * office_closures.LATE, DAY + 3 * office_closures.LATE):
        assert await office_closures.post_failures(later, view.failed_html) == 0
    async with get_session() as db:
        assert (await db.get(Item, (office_closures.MARK, "failures"))).body == {"event": 2, "seen": {}}


@pytest.mark.asyncio
async def test_recovered_task_does_not_send_old_failure(sqlite_db, monkeypatch):
    monkeypatch.setattr(office_closures, "owner_words", AsyncMock(return_value="просьба"))
    assert await office_closures.post_failures(DAY, view.failed_html) == 0
    async with get_session() as db:
        db.add(RoomTaskRow(room="main", task_id="t", title="t", created_by="office_dashboard",
                           project="Vera", status="open"))
        db.add(RoomTaskEventRow(room="main", task_id="t", kind="blocked", agent="claude", at=DAY, data={}))
    assert await office_closures.post_failures(DAY + timedelta(seconds=10), view.failed_html) == 0


@pytest.mark.asyncio
async def test_question_right_after_the_stop_comes_alone(sqlite_db, monkeypatch):
    monkeypatch.setattr(office_closures, "owner_words", AsyncMock(return_value="просьба"))
    assert await office_closures.post_failures(DAY, view.failed_html) == 0
    async with get_session() as db:
        db.add(RoomTaskRow(room="main", task_id="t", title="t", created_by="office_dashboard", project="Vera", status="blocked"))
        db.add(RoomTaskEventRow(room="main", task_id="t", kind="blocked", agent="claude", at=DAY, data={}))
    assert await office_closures.post_failures(DAY + timedelta(seconds=2), view.failed_html) == 0
    async with get_session() as db:
        db.add(RoomTaskQuestionRow(room="main", task_id="t", asked_by="claude", question="?", status="open"))
    assert await office_closures.post_failures(DAY + timedelta(seconds=10), view.failed_html) == 0


async def _expected(event, by):
    async with get_session() as db:
        db.add(OwnerActionRow(system="google", account="a", action="password_changed", params={}, at=DAY,
                              source=RETRO_SOURCE, recorded_by=by, confirmed=True, used_event_id=event))


@pytest.mark.asyncio
@pytest.mark.parametrize("error, came", [
    (TimeoutError(), True), (TelegramBadRequest(method=None, message="synthetic"), False),
    (TelegramRetryAfter(method=None, message="synthetic", retry_after=5), False)])
async def test_alarm_stops_when_settled_but_a_closed_card_never_hides_what_was_refused(sqlite_db, error, came):
    """5: marked by the owner, 6: its card is closed, 7: marked by an agent, 8: still open."""
    async with get_session() as db:
        for event in (5, 6, 7, 8):
            await alarm.raise_alarm(db, event, channel=f"Почта {event}", task_id=f"t{event}")
        db.add(RoomTaskRow(room=office_room(), task_id="t6", title="x", created_by="claude", status="done"))
    for _ in range(4):
        assert await alarm.mail_alarm(DAY, lambda found: (found.title, found.title))
    lost = AsyncMock(side_effect=error)
    await deliver_due(lost, DAY)
    assert lost.await_count == 4  # a closed card does not hide the first attempt
    await _expected(5, "owner")
    await _expected(7, "pult-mcp")
    send = AsyncMock(side_effect=[1, 2, 3, 4])
    later = DAY + timedelta(days=3)
    await deliver_due(send, later)
    assert sorted(call.args[1][-7:] for call in send.await_args_list) == [
        *([] if came else ["Почта 6"]), "Почта 7", "Почта 8"]
    assert [(await body(f"alarm:{event}"))["state"] for event in (5, 6)] == ["dropped", "dropped" if came else "sent"]
    left = await alarm.undelivered_alarms(later)
    assert [(found.event_id, found.may_have_come) for found in left] == ([(6, True)] if came else [])
    await _expected(6, "owner")
    assert "html" not in await body("alarm:5") and not await alarm.undelivered_alarms(later)


@pytest.mark.asyncio
@pytest.mark.parametrize("came", [True, False])
async def test_unclear_alarm_of_a_closed_card_is_not_repeated_and_stays_in_the_pult(sqlite_db, came):
    async with get_session() as db:
        await alarm.raise_alarm(db, 5, channel="Почта", task_id="t")
        db.add(RoomTaskRow(room=office_room(), task_id="t", title="x", created_by="claude", status="done"))
    await alarm.mail_alarm(DAY, lambda found: ("<b>Тревога</b>", "Тревога"))
    send = AsyncMock(side_effect=TimeoutError)
    await deliver_due(send, DAY)
    if came:
        await _in_chat(90210, DAY + timedelta(seconds=1))
    for seconds in (2, 62, 64, 9000):
        await deliver_due(send, DAY + timedelta(seconds=seconds))
    assert send.await_count == 1
    assert [found.may_have_come for found in await alarm.undelivered_alarms(DAY + timedelta(seconds=9000))] == (
        [] if came else [True])

@pytest.mark.asyncio
async def test_alarm_expected_before_the_first_attempt_is_not_sent(sqlite_db):
    async with get_session() as db:
        await alarm.raise_alarm(db, 5, channel="Почта")
    await alarm.mail_alarm(DAY, lambda found: (found.title, found.title))
    await _expected(5, "telegram")
    send = AsyncMock(return_value=1)
    assert await deliver_due(send, DAY) == 0 and not send.await_count


@pytest.mark.asyncio
async def test_alarm_undelivered_for_a_day_is_shown_in_the_pult_and_still_repeated(sqlite_db):
    async with get_session() as db:
        for event in (5, 6):
            await alarm.raise_alarm(db, event, channel="Почта", task_id="closed" if event == 6 else None)
        db.add(RoomTaskRow(room=office_room(), task_id="closed", title="x", created_by="claude", status="done"))
    for _ in range(2):
        assert await alarm.mail_alarm(DAY, lambda found: (found.title, found.title))
    refuse = AsyncMock(side_effect=TelegramBadRequest(method=None, message="synthetic"))
    await deliver_due(refuse, DAY)
    assert not await alarm.undelivered_alarms(DAY + timedelta(days=1) - timedelta(seconds=1))
    late = DAY + timedelta(days=1)
    assert [found.event_id for found in await alarm.undelivered_alarms(late)] == [5, 6]
    await deliver_due(refuse, late)
    assert [found.event_id for found in await alarm.undelivered_alarms(late)] == [5, 6]
    assert await deliver_due(AsyncMock(side_effect=[1, 2]), late + timedelta(hours=2)) == 2
    assert not await alarm.undelivered_alarms(late + timedelta(hours=2))
