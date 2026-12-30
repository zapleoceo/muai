"""Обещанный ответ доходит всегда и один раз; старое задним числом не рассылается."""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from bot_telegram import help_worker, voice_failures, voice_step, voice_texts
from bot_telegram.owner_notices import deliver_notices
from gateway.voice_command import accept_voice_command
from sqlalchemy import update
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.room import owner_task_actions, task_cancel, tasks
from vera_shared.room.jira_only import JIRA_NOTICE
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.chat_echo import VERA_BOT, visible_text
from vera_shared.voice_help.owner_notice import KEY as NOTICE
from vera_shared.voice_help.owner_notice import queue_notice
from vera_shared.voice_help.result_delivery import mark_result_unknown, reserve_result
from vera_shared.voice_help.send_policy import REPEAT_NOTE, due, stamp
from vera_shared.voice_help.sent_echo import remember_sent, seen_sent
from voice_help_kit import (
    OWNER,
    ROOM,
    SECRET,
    Recorder,
    answer,
    help_cmd,
    queue_row,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]
VC, TASK = "vc-help1", "help-vc-help1"


@pytest.fixture(autouse=True)
def _room(monkeypatch):
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)


class TelegramForbiddenError(Exception):
    pass


class Failing(Recorder):
    """Первые `times` отправок падают; `attempts` хранит всё, что пытались отправить."""

    def __init__(self, exc: Exception, times: int = 99) -> None:
        super().__init__()
        self.exc, self.times, self.attempts = exc, times, []

    async def __call__(self, html: str, plain: str) -> int:
        self.attempts.append(plain)
        if len(self.attempts) <= self.times:
            raise self.exc
        return await super().__call__(html, plain)


class Shown(Failing):
    """Ответ виден владельцу, а бот об этом не узнал."""

    async def __call__(self, html: str, plain: str) -> int:
        self.html = html
        return await super().__call__(html, plain)


async def opened(**kw) -> datetime:
    await accept_voice_command(help_cmd(**kw), x_internal_secret=SECRET)
    await voice_step.process_one(Recorder(), OWNER)
    return (await queue_row(VC)).task_opened_at


async def finished(owner_result: str | None = "Готово, бот работает.") -> None:
    held = await tasks.claim(room=ROOM, task_id=TASK, agent="codex", lease_seconds=300)
    await tasks.release(room=ROOM, task_id=TASK, agent="codex", fencing_token=held["fencing_token"],
                        status="done", note="технический итог", owner_result=owner_result)


async def set_row(help_state: str, **source: Any) -> None:
    async with get_session() as s:
        row = await s.get(VoiceCommandRow, VC)
        row.help_state, row.source = help_state, {**row.source, **source}


async def passes(send, start: datetime, minutes=(0, 1, 2, 5, 30, 600, 1200)) -> None:
    for minute in minutes:
        now = start + timedelta(minutes=minute)
        await help_worker.track_help(send, now)
        await deliver_notices(send, now)


async def shown_in_chat(text: str, at: datetime, key: str = "m1", **meta: Any) -> None:
    """Личный чат с ботом глазами юзербота, как его пишет ingestor-telegram."""
    async with get_session() as s:
        s.add(EventRow(source="telegram", source_event_id=key, occurred_at=at, received_at=at,
                       content_text=f"Vera\n---\n{text}",
                       metadata_={"direction": "received", "chat_kind": "private",
                                  "sender_username": VERA_BOT, "msg_id": 9001, **meta}))


#: Как прежняя версия оставляла просьбы, итог которых владелец не получил.
BEFORE_ROLLOUT = [
    ("result_review", {"result_review_reason": "delivery_cutoff"}),
    ("result_review", {"result_review_reason": "missing_final_text"}),
    ("result_review", {"result_review_reason": "stale_unopened"}),
    ("result_unknown", {"delivery": {"owner": "executor", "state": "unknown", "at": "2026-12-25T00:00:00"}}),
    ("result_error", {"result_errors": 5, "delivery": {"owner": "executor", "state": "error"}}),
    ("cancelled", {"execution_outcome": "cancelled"}),
    ("closed", {}),
]


@pytest.mark.parametrize(("state", "source"), BEFORE_ROLLOUT)
async def test_nothing_from_before_the_rollout_is_sent(state, source):
    at = await opened()
    await finished()
    await set_row(state, **source)
    send = Recorder()
    await passes(send, at)
    assert not await voice_failures.notify_failed(send)
    assert send.sent == []


async def test_a_result_older_than_a_week_is_closed_without_sending():
    at = await opened()
    await finished()
    async with get_session() as s:
        await s.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.kind == "done")
                        .values(at=at - timedelta(days=7, hours=1)))
    send = Recorder()
    await passes(send, at)
    row = await queue_row(VC)
    assert (send.sent, row.help_state, row.source["result_review_reason"]) == ([], "result_review", "delivery_expired")


async def test_an_old_failure_notice_is_not_sent():
    at = await opened()
    async with get_session() as s:
        row = await s.get(VoiceCommandRow, VC)
        row.status, row.help_state, row.task_id, row.created_at = "error", None, None, at - timedelta(days=8)
    send = Recorder()
    assert not await voice_failures.notify_failed(send) and send.sent == []
    assert (await queue_row(VC)).notified_at is not None


@pytest.mark.parametrize("first", ["timeout", "crash"])
async def test_an_unclear_result_is_repeated_once_with_a_note(first):
    at = await opened()
    await finished()
    if first == "crash":
        await reserve_result(VC, at - timedelta(minutes=10))
    send = Failing(TimeoutError(), times=int(first == "timeout"))
    await passes(send, at)
    [text] = send.sent
    assert text.startswith(REPEAT_NOTE + "✅ Готово, бот работает.")
    assert (await queue_row(VC)).help_state == "closed"


@pytest.mark.parametrize(("meta", "repeats"), [({}, 0), ({"chat_kind": "group"}, 1), ({"direction": "sent"}, 1),
                                               ({"sender_username": "OtherBot"}, 1),
                                               ({"sender_username": None, "sender_id": 1}, 0),
                                               ({"sender_username": None, "sender_id": 2}, 1)])
async def test_a_result_already_seen_in_the_chat_is_not_repeated(meta, repeats):
    at = await opened()
    await finished()
    lost = Failing(TimeoutError())
    await help_worker.track_help(lost, at)
    visible = lost.attempts[0].partition(" https://")[0]
    await shown_in_chat(visible, at + timedelta(seconds=2), **meta)
    send = Recorder()
    await passes(send, at)
    assert len(send.sent) == repeats
    assert (await queue_row(VC)).help_state == "closed"


async def test_another_request_shown_in_the_chat_does_not_hide_a_lost_result():
    at = await opened()
    await finished()
    await help_worker.track_help(Failing(TimeoutError()), at)
    await shown_in_chat(JIRA_NOTICE, at + timedelta(seconds=20))
    send = Recorder()
    await passes(send, at)
    assert len(send.sent) == 1 and send.sent[0].startswith(REPEAT_NOTE)


async def test_many_events_do_not_hide_the_delivered_result():
    at = await opened()
    await finished()
    lost = Failing(TimeoutError())
    await help_worker.track_help(lost, at)
    await shown_in_chat(lost.attempts[0].partition(" https://")[0], at + timedelta(seconds=2))
    async with get_session() as s:
        s.add_all([EventRow(source="telegram", source_event_id=f"x{n}", occurred_at=at + timedelta(seconds=9),
                            received_at=at, content_text="чат", metadata_={"chat_kind": "group"}) for n in range(250)])
    send = Recorder()
    await passes(send, at)
    assert send.sent == [] and (await queue_row(VC)).help_state == "closed"


@pytest.mark.parametrize(("copies", "repeats"), [(1, 1), (2, 0)])
async def test_the_same_text_for_two_requests_is_counted(copies, repeats):
    at = await opened()
    other = help_cmd("vc-other")
    await accept_voice_command(other, x_internal_secret=SECRET)
    await queue_notice("vc-other", voice_texts.REPROMPT_TEXT, at)
    await deliver_notices(Recorder(), at)
    await queue_notice(VC, voice_texts.REPROMPT_TEXT, at)
    await deliver_notices(Failing(TimeoutError()), at)
    for n in range(copies):
        await shown_in_chat(voice_texts.REPROMPT_TEXT, at + timedelta(seconds=n), key=f"m{n}", msg_id=9001 + n)
    send = Recorder()
    await deliver_notices(send, at + timedelta(minutes=2))
    assert len(send.sent) == repeats


async def test_a_claim_that_never_sent_is_not_confirmed_by_an_earlier_message():
    at = await opened()
    await remember_sent(VC, "Текст", "Текст", at)
    await shown_in_chat("Текст", at)
    assert await seen_sent(VC, at.isoformat()) == 9001
    assert await seen_sent(VC, (at + timedelta(minutes=1)).isoformat()) is None
    assert await seen_sent(VC, None) is None and await seen_sent("no-such", at.isoformat()) is None


async def test_only_the_abandoned_claim_becomes_unknown():
    at = await opened()
    assert await reserve_result(VC, at) is None
    assert not await mark_result_unknown(VC, at, claimed_at="2000-01-01T00:00:00")
    assert not await mark_result_unknown("no-such", at)
    assert (await queue_row(VC)).help_state == "result_pending"


async def test_a_cancelled_request_is_told_with_the_reason():
    at = await opened()
    held = await tasks.claim(room=ROOM, task_id=TASK, agent="codex", lease_seconds=300)
    await task_cancel.cancel(room=ROOM, task_id=TASK, agent="codex", fencing_token=held["fencing_token"],
                             reason="Дубль другой просьбы.")
    send = Recorder()
    await passes(send, at)
    assert send.sent == ["Просьбу отменили, она не выполнена: Дубль другой просьбы. Повтори, если ещё нужно."
                         "\nПросьба: „упал деплой бота, посмотри логи“."]


async def test_own_cancellation_needs_no_message():
    at = await opened()
    await owner_task_actions.cancel_by_owner(room=ROOM, task_id=TASK, reason="Уже не нужно")
    send = Recorder()
    await passes(send, at)
    assert send.sent == [] and (await queue_row(VC)).help_state == "cancelled"


async def test_a_vanished_card_is_told():
    at = await opened()
    async with get_session() as s:
        await s.delete(await s.get(RoomTaskRow, (ROOM, TASK)))
    send = Recorder()
    await passes(send, at)
    assert send.sent == [help_worker.GONE_TEXT + "\nПросьба: „упал деплой бота, посмотри логи“."]


async def test_a_late_help_request_is_told_once():
    late = help_cmd()
    late.spoken_at -= timedelta(minutes=45)
    await accept_voice_command(late, x_internal_secret=SECRET)
    send = Recorder()
    await voice_step.process_one(send, OWNER)
    await passes(send, utc_naive_now())
    [text] = send.sent
    assert text.startswith("Поручение дошло с опозданием (45 мин)")
    row = await queue_row(VC)
    assert row.help_state == "result_review" and row.task_id is None


async def test_a_failure_notice_is_one_event_not_one_per_pass():
    at = await opened()
    async with get_session() as s:
        row = await s.get(VoiceCommandRow, VC)
        row.status, row.help_state, row.task_id = "error", None, None
    send = Failing(TelegramForbiddenError(), times=2)
    for _ in range(10):  # десять витков подряд, раньше — десять попыток
        await voice_failures.notify_failed(send)
    assert len(send.attempts) == 1
    await passes(send, at)
    assert len(send.sent) == 1 and send.sent[0].startswith("Не смогла")
    notice = (await queue_row(VC)).source[NOTICE]
    assert notice["state"] == "sent" and "text" not in notice


async def test_a_notice_with_two_unclear_outcomes_stops():
    at = await opened()
    assert await queue_notice(VC, "Текст", at) and not await queue_notice(VC, "Другой", at)
    send = Failing(TimeoutError())
    await passes(send, at)
    assert send.attempts == ["Текст", REPEAT_NOTE + "Текст"]
    assert (await queue_row(VC)).source[NOTICE]["state"] == "lost"


async def test_a_notice_seen_in_the_chat_is_not_repeated_and_an_old_one_expires():
    at = await opened()
    await queue_notice(VC, "Текст", at)
    await deliver_notices(Failing(TimeoutError()), at)
    await shown_in_chat("Текст", at)
    send = Recorder()
    await passes(send, at)
    assert send.sent == [] and (await queue_row(VC)).source[NOTICE]["message_id"] == 9001
    async with get_session() as s:
        row = await s.get(VoiceCommandRow, VC)
        row.source = {k: v for k, v in row.source.items() if k != NOTICE}
    await queue_notice(VC, "Текст", at)
    await deliver_notices(send, at + timedelta(days=7, hours=1))
    assert send.sent == [] and (await queue_row(VC)).source[NOTICE]["state"] == "lost"


@pytest.mark.parametrize(("crash", "seen", "repeats"), [(False, False, 1), (False, True, 0), (True, True, 0)])
async def test_an_unclear_memory_answer_is_repeated_once(crash, seen, repeats):
    cmd = help_cmd(instruction="что я говорил про отпуск", confidence=None)
    cmd.fragment = []
    await accept_voice_command(cmd, x_internal_secret=SECRET)
    async with get_session() as s:
        row = await s.get(VoiceCommandRow, VC)
        row.help_state, row.acked_at = None, row.created_at
    with patch.object(voice_step, "ask_brain", AsyncMock(return_value=answer())), \
            patch.object(voice_step, "save_event", AsyncMock()):
        lost = Shown(asyncio.CancelledError() if crash else TimeoutError())
        with contextlib.suppress(asyncio.CancelledError):
            await voice_step.process_one(lost, OWNER)
    if seen:
        await shown_in_chat(visible_text(lost.html), utc_naive_now())
    if crash:  # бот упал посреди отправки, строку вернули в очередь, мозг ответил другими словами
        async with get_session() as s:
            row = await s.get(VoiceCommandRow, VC)
            row.status, row.next_attempt_at = "pending", None
        with patch.object(voice_step, "ask_brain", AsyncMock(return_value=replace(answer(), raw="Другой ответ."))), \
                patch.object(voice_step, "save_event", AsyncMock()):
            await voice_step.process_one(Recorder(), OWNER)
        assert (await queue_row(VC)).source[NOTICE]["state"] == "unknown"
    send = Recorder()
    await passes(send, utc_naive_now())
    assert len(send.sent) == repeats
    assert all(text.startswith(REPEAT_NOTE) and "Смотрю логи." in text for text in send.sent)


async def test_stored_times_are_read_as_naive_utc():
    assert stamp("2026-12-25T10:00:00+07:00") == stamp("2026-12-25T03:00:00Z") == datetime(2026, 12, 25, 3)
    assert stamp("мусор") is None and stamp(None) is None and not due("мусор", datetime(2026, 12, 25))
