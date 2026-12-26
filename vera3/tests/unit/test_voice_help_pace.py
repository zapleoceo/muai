"""Слежение за просьбами: редкие проверки ожидающих, сутки без движения, поздний итог."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from bot_telegram import help_worker, voice_step, voice_worker
from bot_telegram.owner_notices import deliver_notices
from gateway.voice_command import accept_voice_command
from sqlalchemy import event, select, update
from vera_shared import voice_commands
from vera_shared.db import engine as db_engine
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.room import questions, task_cancel, tasks
from vera_shared.voice_help.completeness import undecided
from vera_shared.voice_help.hold import ask_owner_once
from vera_shared.voice_help.policy import SOURCE_CONFIRMED
from vera_shared.voice_help.queue_state import SEEN_AT, STALLED, watched_help
from voice_help_kit import (
    OWNER,
    ROOM,
    SECRET,
    Recorder,
    answer,
    hand_to,
    help_cmd,
    messages_in,
    queue_row,
    tasks_in,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]
HOUR, DAY = timedelta(hours=1), timedelta(hours=24)


@pytest.fixture(autouse=True)
def _fresh_service(monkeypatch):
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)
    help_worker._checks.clear()


@contextmanager
def queries():
    seen: list[str] = []
    bind = db_engine.get_engine().sync_engine

    def note(_conn, _cursor, statement, *_rest):
        seen.append(statement)

    event.listen(bind, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(bind, "before_cursor_execute", note)


async def opened(*ids: str, **kw):
    for ident in ids:
        await accept_voice_command(help_cmd(ident, **kw), x_internal_secret=SECRET)
    with patch.object(voice_step, "ask_brain", AsyncMock(return_value=answer())), \
            patch.object(voice_step, "save_event", AsyncMock()):
        for _ in ids:
            await voice_step.process_one(Recorder(), OWNER)
    return (await queue_row(ids[-1])).task_opened_at


async def tick(sender, now):
    await help_worker.track_help(sender, now)
    await deliver_notices(sender, now)


async def finish(ident: str, result: str = "Готово, сервис поднят."):
    held = await tasks.claim(room=ROOM, task_id=f"help-{ident}", agent="codex", lease_seconds=300)
    await tasks.release(room=ROOM, task_id=f"help-{ident}", agent="codex",
                        fencing_token=held["fencing_token"], status="done", note="ок", owner_result=result)


async def ended_at(ident: str, at):
    async with get_session() as s:
        await s.execute(update(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == f"help-{ident}",
            RoomTaskEventRow.kind.in_(("done", "cancelled"))).values(at=at))


async def test_five_waiting_requests_cost_about_one_query_per_pass():
    start = await opened(*(f"vc-{n}" for n in range(5)))
    sender, later = Recorder(), start + 12 * HOUR
    await help_worker.track_help(sender, start + HOUR)      # эскалация
    await help_worker.track_help(sender, later)
    with queries() as seen:
        for second in range(2, 60, 2):   # минута паузы: до неё виток пустой
            await help_worker.track_help(sender, later + timedelta(seconds=second))
    assert len(seen) == 29
    with queries() as seen:
        await help_worker.track_help(sender, later + timedelta(seconds=60))
    assert len(seen) > 1                  # пауза кончилась: просьбы проверены снова


@pytest.mark.parametrize(("idle", "pause"), [
    (timedelta(seconds=20), timedelta(0)),
    (timedelta(minutes=1), timedelta(seconds=6)),
    (timedelta(minutes=5), timedelta(seconds=30)),
    (HOUR, timedelta(minutes=1)),
    (20 * HOUR, timedelta(minutes=1)),
])
async def test_pause_grows_with_idle_time(idle, pause):
    assert help_worker.check_pause(idle) == pause


async def test_new_request_and_executor_reply_are_checked_on_the_next_pass():
    start = await opened("vc-1")
    later = start + 12 * HOUR
    with patch.object(help_worker, "_track_one", AsyncMock(return_value=None)) as check:
        await help_worker.track_help(Recorder(), later)
        await help_worker.track_help(Recorder(), later + timedelta(seconds=2))
        assert [c.args[1].command_id for c in check.await_args_list] == ["vc-1"]
        await opened("vc-2")
        await help_worker.track_help(Recorder(), later + timedelta(seconds=4))
        assert [c.args[1].command_id for c in check.await_args_list] == ["vc-1", "vc-2"]
        async with get_session() as s:
            s.add(RoomTaskEventRow(room=ROOM, task_id="help-vc-1", kind="progress", agent="codex",
                                   at=later + timedelta(seconds=5)))
        await help_worker.track_help(Recorder(), later + timedelta(seconds=6))
        assert [c.args[1].command_id for c in check.await_args_list][2:] == ["vc-1"]


async def test_new_request_is_checked_on_every_pass():
    start = await opened("vc-1")
    with patch.object(help_worker, "_track_one", AsyncMock(return_value=None)) as check:
        for second in (2, 4, 6):
            await help_worker.track_help(Recorder(), start + timedelta(seconds=second))
    assert check.await_count == 3


async def test_result_of_a_long_waiting_request_leaves_on_the_next_pass():
    start = await opened("vc-1")
    sender, later = Recorder(), start + 12 * HOUR
    await tick(sender, later)
    await tick(sender, later + timedelta(seconds=2))
    await finish("vc-1")
    await tick(sender, later + timedelta(seconds=4))
    assert len(sender.sent) == 1 and "сервис поднят" in sender.sent[0]


async def test_vera_heartbeat_is_not_movement_but_executor_is():
    start = await opened("vc-1")
    [before] = await watched_help()
    async with get_session() as s:
        for agent, kind, at in (("vera", None, 3), ("watchdog", "service", 4)):
            s.add(RoomTaskEventRow(room=ROOM, task_id="help-vc-1", kind="heartbeat", agent=agent,
                                   source_kind=kind, at=start + at * HOUR))
    assert await watched_help() == [before]
    async with get_session() as s:
        s.add(RoomTaskEventRow(room=ROOM, task_id="help-vc-1", kind="progress", agent="codex",
                               at=start + 5 * HOUR))
    [after] = await watched_help()
    assert after.mark != before.mark and after.moved_at == start + 5 * HOUR


async def test_day_without_movement_is_told_once_and_late_result_arrives():
    start = await opened("vc-1")
    sender = Recorder()
    await tick(sender, start + timedelta(minutes=5))
    await tick(sender, start + timedelta(minutes=5) + DAY)
    assert len(sender.sent) == 1 and "сутки нет движения" in sender.sent[0]
    assert (await queue_row("vc-1")).help_state == STALLED
    help_worker._checks.clear()             # служба перезапущена
    for hours in (25, 30, 60):
        await tick(sender, start + hours * HOUR)
    assert len(sender.sent) == 1 and await watched_help() == []

    late = start + 72 * HOUR
    await finish("vc-1")
    await ended_at("vc-1", late)
    await tick(sender, late)
    await tick(sender, late + timedelta(seconds=2))
    await tick(sender, late + timedelta(seconds=4))
    assert len(sender.sent) == 2 and "сервис поднят" in sender.sent[1]
    assert (await queue_row("vc-1")).help_state == "closed"


async def test_late_cancellation_after_the_notice_is_told_too():
    start = await opened("vc-1")
    sender = Recorder()
    await tick(sender, start + timedelta(minutes=5))
    await tick(sender, start + timedelta(minutes=5) + DAY)
    late = start + 72 * HOUR
    held = await tasks.claim(room=ROOM, task_id="help-vc-1", agent="codex", lease_seconds=300)
    await task_cancel.cancel(room=ROOM, task_id="help-vc-1", agent="codex",
                             fencing_token=held["fencing_token"], reason="устарело")
    await ended_at("vc-1", late)
    for second in (0, 2, 4):
        await tick(sender, late + timedelta(seconds=second))
    assert len(sender.sent) == 2 and help_worker.CANCELLED_TEXT in sender.sent[1]


async def test_restart_between_notice_and_final_state_does_not_repeat_it():
    start = await opened("vc-1")
    sender = Recorder()
    await tick(sender, start + timedelta(minutes=5))
    with patch.object(help_worker, "mark_stalled", AsyncMock(side_effect=ConnectionError)):
        await tick(sender, start + timedelta(minutes=5) + DAY)
    help_worker._checks.clear()
    await tick(sender, start + timedelta(minutes=6) + DAY)
    assert len(sender.sent) == 1 and (await queue_row("vc-1")).help_state == STALLED


async def test_requests_stuck_before_the_release_end_silently():
    ids = [f"vc-{n}" for n in range(5)]
    start = await opened(*ids)
    sender = Recorder()
    for second in (0, 2):
        await tick(sender, start + 3 * DAY + timedelta(seconds=second))
    assert sender.sent == []
    assert {(await queue_row(i)).help_state for i in ids} == {STALLED}


async def owner_answers(text: str, at):
    [q] = await questions.questions_of(ROOM, "help-vc-1")
    await questions.answer(room=ROOM, task_id="help-vc-1", qid=q["qid"], text=text)
    async with get_session() as s:
        await s.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.kind == "answered").values(at=at))


@pytest.mark.parametrize("seen_before", [True, False], ids=["watched", "before-release"])
@pytest.mark.parametrize("question", ["source", "details"])
async def test_owner_answer_after_a_day_puts_the_task_to_work_and_result_arrives(question, seen_before):
    start = await opened("vc-1", doubts=["blind"] if question == "source" else [])
    if question == "details":
        await ask_owner_once(ROOM, "help-vc-1", "Какой отчёт отправить?")
        async with get_session() as s:
            (await s.get(RoomTaskRow, (ROOM, "help-vc-1"))).auto_pickup = False
    sender = Recorder()
    if seen_before:
        await tick(sender, start + timedelta(minutes=1))
    await tick(sender, start + timedelta(minutes=5) + DAY)
    assert (await queue_row("vc-1")).help_state == STALLED and len(sender.sent) == seen_before

    late = start + 25 * HOUR
    await owner_answers("да" if question == "source" else "по складу", late)
    for second in (2, 4):
        await tick(sender, late + timedelta(seconds=second))
    [task] = await tasks_in(ROOM)
    assert task.auto_pickup is True
    if question == "source":
        assert SOURCE_CONFIRMED in [r["ref"] for r in task.refs]
    else:
        assert "Уточнение владельца: по складу" in task.next_action

    await finish("vc-1")
    await ended_at("vc-1", late + HOUR)
    await tick(sender, late + HOUR)
    assert "сервис поднят" in sender.sent[-1] and len(sender.sent) == seen_before + 1


async def test_stalled_request_says_that_it_waits_for_the_owner():
    start = await opened("vc-1", doubts=["blind"])
    sender = Recorder()
    await tick(sender, start + timedelta(minutes=1))
    await tick(sender, start + timedelta(minutes=5) + DAY)
    assert len(sender.sent) == 1 and help_worker.WAITING_TEXT in sender.sent[0]
    assert help_worker.STALLED_TEXT not in sender.sent[0]


async def test_late_no_of_the_owner_cancels_the_request_without_a_message():
    start = await opened("vc-1", doubts=["blind"])
    sender = Recorder()
    await tick(sender, start + timedelta(minutes=1))
    await tick(sender, start + timedelta(minutes=5) + DAY)
    late = start + 48 * HOUR
    await owner_answers("нет", late)
    for second in (2, 4):
        await tick(sender, late + timedelta(seconds=second))
    [task] = await tasks_in(ROOM)
    assert task.status == "cancelled" and task.auto_pickup is False
    assert (await queue_row("vc-1")).help_state == "cancelled" and len(sender.sent) == 1


async def returned_messages():
    return [m for m in await messages_in(ROOM) if "-returned-" in m.message_id]


@pytest.mark.parametrize("stalled_first", [True, False])
async def test_nobody_took_it_after_the_answer_agents_first_then_the_owner_once(stalled_first):
    start = await opened("vc-1", doubts=["blind"])
    sender = Recorder()
    await tick(sender, start + timedelta(minutes=1))
    answered = start + HOUR
    if stalled_first:
        answered += DAY
        await tick(sender, answered - timedelta(minutes=1))
    before = len(sender.sent)
    await owner_answers("да", answered)
    for second in (2, 4):
        await tick(sender, answered + timedelta(seconds=second))
    async with get_session() as s:
        task = await s.get(RoomTaskRow, (ROOM, "help-vc-1"))
        task.status, task.lease_holder, task.pending_handoff_to = "blocked", "codex", "claude"

    returned = answered + DAY + HOUR
    await tick(sender, returned)
    [task] = await tasks_in(ROOM)
    assert (task.status, task.lease_holder, task.pending_handoff_to, task.auto_pickup) == ("open", None, None, True)
    [message] = await returned_messages()
    assert message.to_agent == "dot" and len(sender.sent) == before

    help_worker._checks.clear()  # служба перезапущена
    await tick(sender, returned + 23 * HOUR)
    assert len(sender.sent) == before
    for hours in (25, 26, 60):
        await tick(sender, returned + hours * HOUR)
    assert len(sender.sent) == before + 1 and help_worker.NOT_TAKEN_TEXT in sender.sent[-1]
    assert len(await returned_messages()) == 1 and (await queue_row("vc-1")).help_state == STALLED


async def test_restart_between_the_return_and_its_mark_does_not_tell_the_coordinator_twice():
    start = await opened("vc-1", doubts=["blind"])
    sender = Recorder()
    await tick(sender, start + timedelta(minutes=1))
    await owner_answers("да", start + HOUR)
    await tick(sender, start + HOUR)
    with patch.object(help_worker, "mark_returned", AsyncMock(side_effect=ConnectionError)):
        await tick(sender, start + 26 * HOUR)
    help_worker._checks.clear()
    await tick(sender, start + 26 * HOUR + timedelta(minutes=1))
    async with get_session() as s:
        events = (await s.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "unblocked"))).all()
    assert len(await returned_messages()) == len(events) == 1 and sender.sent == []


async def test_card_waiting_for_another_card_is_not_opened():
    start = await opened("vc-1", doubts=["blind"])
    sender = Recorder()
    await tick(sender, start + timedelta(minutes=1))
    await owner_answers("да", start + HOUR)
    await tick(sender, start + HOUR)
    async with get_session() as s:
        s.add(RoomTaskRow(room=ROOM, task_id="other", title="x", created_by="claude", status="open"))
        task = await s.get(RoomTaskRow, (ROOM, "help-vc-1"))
        task.status, task.depends_on = "blocked", ["other"]
    await tick(sender, start + 26 * HOUR)
    assert not await returned_messages()
    async with get_session() as s:
        assert (await s.get(RoomTaskRow, (ROOM, "help-vc-1"))).status == "blocked"


async def test_taken_after_the_return_is_not_reported():
    start = await opened("vc-1", doubts=["blind"])
    sender = Recorder()
    await tick(sender, start + timedelta(minutes=1))
    await owner_answers("да", start + HOUR)
    await tick(sender, start + HOUR)
    await tick(sender, start + 26 * HOUR)
    assert len(await returned_messages()) == 1
    async with get_session() as s:
        s.add(RoomTaskEventRow(room=ROOM, task_id="help-vc-1", kind="progress", agent="codex",
                               at=start + 30 * HOUR))
    await tick(sender, start + 52 * HOUR)
    assert sender.sent == []


async def test_unclear_answer_does_not_put_an_unconfirmed_request_to_work():
    start = await opened("vc-1", doubts=["blind"])
    sender = Recorder()
    await tick(sender, start + timedelta(minutes=1))
    await owner_answers("не помню", start + HOUR)
    await tick(sender, start + HOUR)
    await tick(sender, start + 26 * HOUR)
    [task] = await tasks_in(ROOM)
    assert task.auto_pickup is False and not await returned_messages()
    assert len(sender.sent) == 1 and help_worker.STALLED_TEXT in sender.sent[0]


async def test_second_day_without_movement_is_not_told_again():
    start = await opened("vc-1")
    sender = Recorder()
    await tick(sender, start + timedelta(minutes=1))
    await tick(sender, start + timedelta(minutes=5) + DAY)
    async with get_session() as s:
        s.add(RoomTaskEventRow(room=ROOM, task_id="help-vc-1", kind="progress", agent="codex",
                               at=start + 30 * HOUR))
    for hours in (31, 32, 60):
        await tick(sender, start + hours * HOUR)
    assert len(sender.sent) == 1 and (await queue_row("vc-1")).help_state == STALLED


async def test_working_executor_is_not_reported_as_stalled():
    start = await opened("vc-1")
    sender = Recorder()
    await hand_to(ROOM, "help-vc-1", "codex")
    await tick(sender, start + timedelta(minutes=1))
    async with get_session() as s:
        s.add(RoomTaskEventRow(room=ROOM, task_id="help-vc-1", kind="progress", agent="codex",
                               at=start + 20 * HOUR))
    await tick(sender, start + 30 * HOUR)
    row = await queue_row("vc-1")
    assert sender.sent == [] and row.help_state == "taken" and SEEN_AT in row.source


async def test_scheduled_retry_waits_for_its_time_without_checks():
    start = await opened("vc-1")
    now = start + timedelta(minutes=1)
    async with get_session() as s:
        row = await s.get(VoiceCommandRow, "vc-1")
        row.help_state = "result_error"
        row.source = {**row.source, "result_retry_at": (now + HOUR).isoformat()}
    with patch.object(help_worker, "_track_one", AsyncMock(return_value=None)) as check:
        await help_worker.track_help(Recorder(), now)
        await help_worker.track_help(Recorder(), now + timedelta(minutes=30))
        assert check.await_count == 1
        await help_worker.track_help(Recorder(), now + HOUR)
        assert check.await_count == 2


async def test_failed_check_is_repeated_soon():
    start = await opened("vc-1")
    later = start + 20 * HOUR
    with patch.object(help_worker, "_track_one", AsyncMock(side_effect=ConnectionError)) as check:
        await help_worker.track_help(Recorder(), later)
        await help_worker.track_help(Recorder(), later + timedelta(seconds=2))
        assert check.await_count == 1
        await help_worker.track_help(Recorder(), later + timedelta(seconds=30))
        assert check.await_count == 2


async def test_claim_reads_only_the_oldest_row():
    for ident in ("vc-1", "vc-2", "vc-3"):
        await accept_voice_command(help_cmd(ident), x_internal_secret=SECRET)
    looked: list[str] = []

    def skip(row):
        looked.append(row.command_id)
        return undecided(row)

    row = await voice_commands.claim_command(skip=skip)
    assert row is not None and looked == [row.command_id]
    assert (row.status, row.attempts) == ("processing", 1)


async def test_claim_reads_the_text_of_the_taken_row_only():
    await accept_voice_command(help_cmd("vc-1"), x_internal_secret=SECRET)
    with queries() as seen:
        row = await voice_commands.claim_command(skip=undecided)
    reads = [q for q in seen if q.lstrip().upper().startswith("SELECT")]
    assert row is not None and row.command_id == "vc-1" and row.instruction
    assert ["instruction" in q for q in reads] == [False, True]   # кандидат узко, взятая целиком
    assert (row.status, row.attempts) == ("processing", 1)


async def test_nothing_stale_costs_one_select_and_no_update():
    await accept_voice_command(help_cmd("vc-1"), x_internal_secret=SECRET)
    with queries() as seen:
        assert await voice_commands.revive_stale() == 0
    assert len(seen) == 1 and seen[0].lstrip().upper().startswith("SELECT")


async def test_claim_passes_a_skipped_row_and_leaves_it_untouched():
    for ident in ("vc-1", "vc-2"):
        await accept_voice_command(help_cmd(ident), x_internal_secret=SECRET)
    first = await voice_commands.claim_command(skip=lambda r: r.command_id == "vc-1")
    assert first is not None and first.command_id == "vc-2"
    waiting = await queue_row("vc-1")
    assert (waiting.status, waiting.attempts) == ("pending", 0)
    assert await voice_commands.claim_command(skip=lambda _r: True) is None


async def test_stale_commands_are_looked_for_once_a_minute():
    clock, passes = [100.0], []

    async def pause(_seconds):
        passes.append(clock[0])
        clock[0] += 2
        if len(passes) == 31:
            raise asyncio.CancelledError

    revive = AsyncMock(return_value=0)
    with patch.object(voice_worker, "revive_stale", revive), \
            patch.object(voice_worker.time, "monotonic", lambda: clock[0]), \
            patch.object(voice_worker.asyncio, "sleep", pause), \
            patch.object(voice_worker, "notify_failed", AsyncMock()), \
            patch.object(voice_worker, "track_help", AsyncMock()), \
            patch.object(voice_worker, "deliver_notices", AsyncMock()), \
            patch.object(voice_worker, "process_one", AsyncMock(return_value=False)), \
            pytest.raises(asyncio.CancelledError):
        await voice_worker.run_forever(Recorder(), OWNER)
    assert revive.await_count == 2          # сразу после запуска и через минуту

