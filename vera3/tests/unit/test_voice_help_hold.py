"""Срочная задача ждёт исполнителя: очередь не done до claim, удержание, получатель dot.

Закрепляем: задача в `room_task_next` (auto_pickup); строка очереди
`status=opened`, пока задачу не взяли, и закрывается на claim. Неподтверждённый
источник — один вопрос владельцу (повтор и рестарт его не дублируют), задача
не выдаётся до ответа; ответ владельца — ref `source_confirmed` и обычный
next_action, ответ не владельца удержание не снимает. Поручение про dot —
получатель результата dot, ответственный прежний.
"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from bot_telegram import (
    help_worker,
    office_questions,
    voice_failures,
    voice_step,
    voice_texts,
)
from gateway.voice_command import accept_voice_command
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.room import questions, tasks
from vera_shared.room.jira_only import JIRA_NOTICE
from vera_shared.room.task_queue import next_task
from vera_shared.room.tasks import TaskBusy
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.hold import ask_owner_once
from vera_shared.voice_help.policy import (
    CONFIRMED_NOTE,
    DOT_RESULT_NOTE,
    RESULT_RECIPIENT_REF,
    SOURCE_CONFIRMED,
    UNCERTAIN_HOLD,
    routes_to_dot,
)
from vera_shared.voice_help.preliminary import handoff_text
from voice_help_kit import (
    OWNER,
    ROOM,
    SECRET,
    Recorder,
    answer,
    hand_to,
    help_cmd,
    queue_row,
    tasks_in,
)


def uses_db(test):
    return pytest.mark.asyncio(pytest.mark.usefixtures("sqlite_db")(test))


@pytest.fixture(autouse=True)
def _test_room(monkeypatch):
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)


async def _open(command_id: str = "vc-h", **kw) -> Recorder:
    await accept_voice_command(help_cmd(command_id, **kw), x_internal_secret=SECRET)
    rec = Recorder()
    with patch.object(voice_step, "ask_brain", AsyncMock(return_value=answer())), \
         patch.object(voice_step, "save_event", AsyncMock()):
        assert await voice_step.process_one(rec, OWNER)
        assert not await voice_step.process_one(rec, OWNER)
    return rec


async def _pick(agent: str = "claude"):
    return await next_task(room=ROOM, agent=agent, project=None, lease_seconds=900,
                           session=None, account=None)


@uses_db
async def test_queue_row_waits_for_claim_then_closes():
    rec = await _open()
    row = await queue_row("vc-h")
    assert (row.status, row.help_state) == ("opened", "opened") and row.instruction
    now = row.task_opened_at
    assert await help_worker.track_help(rec, now + timedelta(minutes=1)) == 0
    assert (await queue_row("vc-h")).status == "opened"
    await hand_to(ROOM, "help-vc-h", "claude")
    assert await help_worker.track_help(rec, now + timedelta(minutes=2)) == 1
    assert rec.sent == [handoff_text(row.instruction)]  # only Vera's preliminary
    row = await queue_row("vc-h")
    assert (row.status, row.help_state) == ("opened", "taken") and row.instruction


@uses_db
async def test_uncertain_holds_until_owner_answers():
    rec = await _open(doubts=["blind"])
    [task] = await tasks_in(ROOM)
    assert UNCERTAIN_HOLD in task.next_action
    assert task.auto_pickup is False
    [q] = await questions.questions_of(ROOM, "help-vc-h")
    assert q["status"] == "open"
    assert not await ask_owner_once(ROOM, "help-vc-h")
    assert len(await questions.questions_of(ROOM, "help-vc-h")) == 1
    assert await _pick() is None
    now = (await queue_row("vc-h")).task_opened_at
    await questions.answer(room=ROOM, task_id="help-vc-h", qid=q["qid"], text="да",
                           by="codex")
    await help_worker.track_help(rec, now + timedelta(seconds=30))
    [task] = await tasks_in(ROOM)
    assert SOURCE_CONFIRMED not in [r["ref"] for r in task.refs]
    await questions.answer(room=ROOM, task_id="help-vc-h", qid=q["qid"], text="да, я")
    await help_worker.track_help(rec, now + timedelta(seconds=40))
    await help_worker.track_help(rec, now + timedelta(seconds=50))
    [task] = await tasks_in(ROOM)
    assert [r["ref"] for r in task.refs].count(SOURCE_CONFIRMED) == 1
    assert task.next_action.startswith(CONFIRMED_NOTE)
    assert UNCERTAIN_HOLD not in task.next_action
    assert task.auto_pickup is True
    # B1: ответ обработан — вопрос бота закрыт, иначе answered без ack выводит задачу из next
    [q] = await questions.questions_of(ROOM, "help-vc-h")
    assert (q["status"], q["ack_by"]) == ("acked", "vera")
    assert (await _pick())["task_id"] == "help-vc-h"


@uses_db
async def test_direct_claim_waits_for_owner_decision():
    rec = await _open(doubts=["blind"])
    [q] = await questions.questions_of(ROOM, "help-vc-h")
    with pytest.raises(TaskBusy, match="unconfirmed voice source"):
        await tasks.claim(room=ROOM, task_id="help-vc-h", agent="codex",
                          lease_seconds=900)
    await questions.answer(room=ROOM, task_id="help-vc-h", qid=q["qid"],
                           text="может быть")
    assert await _pick() is None
    with pytest.raises(TaskBusy, match="unconfirmed voice source"):
        await tasks.claim(room=ROOM, task_id="help-vc-h", agent="codex",
                          lease_seconds=900)
    [task] = await tasks_in(ROOM)
    assert task.auto_pickup is False
    assert SOURCE_CONFIRMED not in [r["ref"] for r in task.refs]
    now = (await queue_row("vc-h")).task_opened_at
    assert await help_worker.track_help(rec, now + timedelta(seconds=30)) == 0


@uses_db
async def test_legacy_auto_pickup_stays_held_after_ambiguous_answer():
    rec = await _open(doubts=["blind"])
    async with get_session() as session:
        row = await session.get(RoomTaskRow, (ROOM, "help-vc-h"))
        row.auto_pickup = True  # задача, созданная до исправления
    [q] = await questions.questions_of(ROOM, "help-vc-h")
    await questions.answer(room=ROOM, task_id="help-vc-h", qid=q["qid"],
                           text="не уверен")
    assert await _pick() is None
    now = (await queue_row("vc-h")).task_opened_at
    assert await help_worker.track_help(rec, now + timedelta(seconds=30)) == 0
    with pytest.raises(TaskBusy, match="unconfirmed voice source"):
        await tasks.claim(room=ROOM, task_id="help-vc-h", agent="codex",
                          lease_seconds=900)


@uses_db
async def test_legacy_holder_cannot_enable_unverified_auto_pickup():
    await _open(doubts=["blind"])
    async with get_session() as session:
        row = await session.get(RoomTaskRow, (ROOM, "help-vc-h"), with_for_update=True)
        tasks.apply_claim(row, agent="codex", now=utc_naive_now(), lease_seconds=60,
                          session=None, account=None)
        token = row.fencing_token
    with pytest.raises(TaskBusy, match="cannot remove hold"):
        await tasks.update(room=ROOM, task_id="help-vc-h", agent="codex",
                           fencing_token=token, auto_pickup=True)
    [task] = await tasks_in(ROOM)
    assert task.auto_pickup is False
    with pytest.raises(TaskBusy, match="cannot remove hold"):
        await tasks.update(room=ROOM, task_id="help-vc-h", agent="codex",
                           fencing_token=token, refs=[])
    with pytest.raises(TaskBusy, match="cannot remove hold"):
        await tasks.update(room=ROOM, task_id="help-vc-h", agent="codex",
                           fencing_token=token,
                           refs=[*task.refs, {"kind": "source", "ref": SOURCE_CONFIRMED}])


@uses_db
async def test_owner_denial_cancels_without_claim():
    rec = await _open(doubts=["blind"])
    [q] = await questions.questions_of(ROOM, "help-vc-h")
    await questions.answer(room=ROOM, task_id="help-vc-h", qid=q["qid"],
                           text="нет, это не я")
    now = (await queue_row("vc-h")).task_opened_at
    assert await help_worker.track_help(rec, now + timedelta(seconds=30)) == 1
    [task] = await tasks_in(ROOM)
    assert task.status == "cancelled"
    assert task.auto_pickup is False
    assert SOURCE_CONFIRMED not in [r["ref"] for r in task.refs]
    assert await _pick() is None
    with pytest.raises(TaskBusy, match="cancelled"):
        await tasks.claim(room=ROOM, task_id="help-vc-h", agent="codex",
                          lease_seconds=900)
    assert (await queue_row("vc-h")).status == "cancelled"


@uses_db
async def test_owner_answer_lifts_then_claims():
    rec = await _open(doubts=["blind"])
    [q] = await questions.questions_of(ROOM, "help-vc-h")
    await questions.answer(room=ROOM, task_id="help-vc-h", qid=q["qid"], text="да")
    with pytest.raises(TaskBusy, match="unconfirmed voice source"):
        await tasks.claim(room=ROOM, task_id="help-vc-h", agent="codex",
                          lease_seconds=900)
    now = (await queue_row("vc-h")).task_opened_at
    assert await help_worker.track_help(rec, now + timedelta(seconds=30)) == 0
    await hand_to(ROOM, "help-vc-h", "codex")
    assert await help_worker.track_help(rec, now + timedelta(minutes=1)) == 1
    [task] = await tasks_in(ROOM)
    assert SOURCE_CONFIRMED in [r["ref"] for r in task.refs]
    assert (await queue_row("vc-h")).status == "opened"


@uses_db
async def test_dot_phrase_sets_result_recipient_not_responsible():
    await _open(instruction="подними переписку с Dot про бюджет")
    [task] = await tasks_in(ROOM)
    assert task.responsible == "Claude"
    assert DOT_RESULT_NOTE in task.next_action
    assert RESULT_RECIPIENT_REF in [r["ref"] for r in task.refs]


@pytest.mark.parametrize(("text", "dot"), [
    ("спроси у ChatGPT", True), ("напиши доцу", True), ("глянь дотс", True),
    ("переписку с DOT найди", True), ("посмотри логи бота", False),
    ("anecdote про кота", False),
])
def test_routes_to_dot(text, dot):
    assert routes_to_dot(text) is dot


@uses_db
async def test_uncertain_task_cannot_auto_pick_before_question_exists():
    from vera_shared.voice_help import room_intake

    with patch.object(room_intake, "ask_owner_once", AsyncMock()):
        await room_intake.open_help_task(
            command_id="vc-pre-question", event_id=None, instruction="посмотри логи",
            source={"guard": "blind", "doubts": ["blind"]}, uncertain=True)
    [task] = await tasks_in(ROOM)
    assert task.auto_pickup is False
    assert await _pick() is None


@uses_db
async def test_already_confirmed_task_gets_its_bot_question_acked_idempotently():
    """Легаси: source_confirmed уже стоит, вопрос бота остался answered: снятие удержания его подтверждает."""
    from vera_shared.voice_help.hold import lift_hold
    await _open(doubts=["blind"])
    [q] = await questions.questions_of(ROOM, "help-vc-h")
    await questions.answer(room=ROOM, task_id="help-vc-h", qid=q["qid"], text="да")
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (ROOM, "help-vc-h"))
        row.refs = [*row.refs, {"kind": "source", "ref": SOURCE_CONFIRMED}]
        row.auto_pickup = True
    [q] = await questions.questions_of(ROOM, "help-vc-h")
    assert q["status"] == "answered"  # ответ карточку не держит, но ещё не прочитан
    assert await lift_hold(ROOM, "help-vc-h", "act") is False  # уже подтверждена
    [q] = await questions.questions_of(ROOM, "help-vc-h")
    assert (q["status"], q["ack_by"]) == ("acked", "vera")
    assert await lift_hold(ROOM, "help-vc-h", "act") is False  # повтор безвреден
    assert (await _pick())["task_id"] == "help-vc-h"


@uses_db
@pytest.mark.parametrize("asked_before", [False, True])
async def test_a_request_that_became_work_ends_with_one_neutral_notice(monkeypatch, asked_before):
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    rec = await _open(doubts=["blind"])
    assert not asked_before or await office_questions.send_next(rec, OWNER, 1)
    before = len(rec.sent)
    async with get_session() as s:
        (await s.get(RoomTaskRow, (ROOM, "help-vc-h"))).refs = [
            {"kind": "source", "ref": "source_uncertain: blind"}, {"kind": "jira", "ref": "X-1"}]
    assert not await office_questions.send_next(rec, OWNER, 1)
    now = (await queue_row("vc-h")).task_opened_at
    assert await help_worker.track_help(rec, now + timedelta(seconds=30)) == 1
    row = await queue_row("vc-h")
    assert (row.status, row.help_state, row.instruction) == ("done", "closed", "")
    [q] = await questions.questions_of(ROOM, "help-vc-h")
    assert q["status"] == "open"  # the Pult keeps the blocker
    await questions.answer(room=ROOM, task_id="help-vc-h", qid=q["qid"], text="да, я")
    assert await help_worker.track_help(rec, now + timedelta(minutes=9)) == 0
    assert not await voice_step.process_one(rec, OWNER) and not await voice_failures.notify_failed(rec)
    assert rec.sent[before:] == [JIRA_NOTICE]
    [task] = await tasks_in(ROOM)
    assert SOURCE_CONFIRMED not in str(task.refs) and not task.auto_pickup and await _pick() is None


@uses_db
async def test_an_unclear_notice_is_repeated_once():
    await _open(doubts=["blind"])
    async with get_session() as s:
        (await s.get(RoomTaskRow, (ROOM, "help-vc-h"))).refs = [{"kind": "jira", "ref": "X-1"}]
    send = AsyncMock(side_effect=RuntimeError)
    now = (await queue_row("vc-h")).task_opened_at
    await help_worker.track_help(send, now)
    for minutes in (9, 12, 15):
        await help_worker.track_help(send, now + timedelta(minutes=minutes))
    assert send.await_count == 2 and (await queue_row("vc-h")).help_state == "result_unknown"


@uses_db
async def test_a_personal_voice_question_is_delivered_answered_and_executed(monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    rec = await _open(doubts=["blind"])
    assert await office_questions.send_next(rec, OWNER, 1) and "Это ты сказал?" in rec.sent[-1]
    [q] = await questions.questions_of(ROOM, "help-vc-h")
    await questions.answer(room=ROOM, task_id="help-vc-h", qid=q["qid"], text="да, я")
    await help_worker.track_help(rec, (await queue_row("vc-h")).task_opened_at)
    assert JIRA_NOTICE not in rec.sent and (await _pick())["task_id"] == "help-vc-h"


WINDOWS = pytest.mark.parametrize("window,quoted", [
    *((name, False) for name in (
        "SIN-1 — Jira", "IT STEP — Google Docs", "SinHRM — Google Chrome", "SINOS-12 — board", "SintOS — VS Code",
        "Stepan2 — VS Code", "Merge requests · GitLab", "mail.itstep.org — Edge")),
    *((name, True) for name in ("myAI — vera3", "Step 2 of 3 — Setup", "Sin City — YouTube"))])


@uses_db
@WINDOWS
async def test_a_failed_request_is_quoted_only_outside_a_work_window(window, quoted):
    await accept_voice_command(help_cmd("vc-j", window_title=window), x_internal_secret=SECRET)
    async with get_session() as s:
        failed = await s.get(type(await queue_row("vc-j")), "vc-j")
        failed.status, failed.error = "error", "RuntimeError"
    rec = Recorder()
    assert await voice_failures.notify_failed(rec) == 1 and not await voice_failures.notify_failed(rec)
    assert len(rec.sent) == 1 and rec.sent[0].startswith("Не смогла") and ("упал деплой" in rec.sent[0]) is quoted


@uses_db
@WINDOWS
async def test_a_late_request_is_quoted_only_outside_a_work_window(window, quoted):
    late = help_cmd("vc-late", window_title=window, confidence=None)
    late.spoken_at -= timedelta(hours=2)
    await accept_voice_command(late, x_internal_secret=SECRET)
    rec = Recorder()
    assert await voice_step.process_one(rec, OWNER)
    [text] = rec.sent
    assert text.startswith("Поручение дошло с опозданием (120 мин), не выполняю") and text.endswith("если ещё нужно.")
    assert ("упал деплой" in text) is quoted


@uses_db
@WINDOWS
@pytest.mark.parametrize("acked", [False, True])  # True: a retry of a command acknowledged before
async def test_a_command_of_an_old_listener_is_not_answered_in_a_work_window(window, quoted, acked):
    await accept_voice_command(help_cmd("vc-old", window_title=window, confidence=None), x_internal_secret=SECRET)
    if acked:
        async with get_session() as s:
            (await s.get(VoiceCommandRow, "vc-old")).acked_at = utc_naive_now()
    rec, ask = Recorder(), AsyncMock(return_value=answer())
    with patch.object(voice_step, "ask_brain", ask), patch.object(voice_step, "save_event", AsyncMock()):
        assert await voice_step.process_one(rec, OWNER)
        assert not await voice_step.process_one(rec, OWNER)
    row = await queue_row("vc-old")
    assert (row.status, row.instruction) == ("done", "") and not await voice_failures.notify_failed(rec)
    assert ask.await_count == quoted
    if quoted:
        assert len(rec.sent) == 2 - acked and "Смотрю логи." in rec.sent[-1]
        assert acked or "упал деплой" in rec.sent[0]
    else:
        assert rec.sent == [voice_texts.NOT_DONE_TEXT]


@uses_db
async def test_a_proven_personal_command_is_answered_by_vera():
    await accept_voice_command(help_cmd("vc-own", instruction="сколько будет дважды два?"), x_internal_secret=SECRET)
    rec, ask = Recorder(), AsyncMock(return_value=answer())
    with patch("bot_telegram.preliminary.ask_brain", ask):
        assert await voice_step.process_one(rec, OWNER)
    ask.assert_awaited_once()
    assert rec.sent == ["Смотрю логи."]


async def _fail(command_id, error="RuntimeError", **fields):
    async with get_session() as s:
        row = await s.get(VoiceCommandRow, command_id)
        row.status, row.error = "error", error
        for key, value in fields.items():
            setattr(row, key, value)


@uses_db
async def test_a_failure_without_its_queue_row_is_not_quoted():
    await accept_voice_command(help_cmd("vc-gone"), x_internal_secret=SECRET)
    await _fail("vc-gone")
    rec = Recorder()
    with patch.object(voice_failures, "get_command", AsyncMock(return_value=None)):
        assert await voice_failures.notify_failed(rec) == 1
    assert rec.sent == ["Не смогла выполнить голосовое поручение."]


@uses_db
async def test_a_request_that_office_refused_as_work_gets_the_neutral_line():
    """Neither the words nor the window say that it is work, there is no card."""
    await accept_voice_command(help_cmd("vc-refused"), x_internal_secret=SECRET)
    await _fail("vc-refused", "JiraOnly")
    rec = Recorder()
    assert await voice_failures.notify_failed(rec) == 1 and rec.sent == [JIRA_NOTICE]


@uses_db
@WINDOWS
async def test_a_failure_links_only_a_personal_card(window, quoted):
    await accept_voice_command(help_cmd("vc-card", window_title=window), x_internal_secret=SECRET)
    await _fail("vc-card", task_id="help-missing")  # the card is closed or gone, so the failure is reported
    rec = Recorder()
    assert await voice_failures.notify_failed(rec) == 1
    assert ("упал деплой" in rec.sent[0]) is quoted and ("help-missing" in rec.sent[0]) is quoted


@uses_db
@pytest.mark.parametrize("doubts", [[], ["blind"]])
async def test_a_question_about_a_request_in_a_work_window_does_not_quote_it(monkeypatch, doubts):
    from vera_shared.voice_help import room_intake

    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    await room_intake.open_help_task(
        command_id="vc-w", event_id=None, instruction="упал деплой бота",
        source={"window_title": "SIN-1 — Jira", "doubts": doubts}, uncertain=bool(doubts),
        question="" if doubts else "Какой деплой упал?")
    rec = Recorder()
    assert await office_questions.send_next(rec, OWNER, 1)
    assert "Голосовая просьба" in rec.sent[0] and "деплой" not in rec.sent[0].casefold()
    [task] = await tasks_in(ROOM)
    assert "упал деплой бота" in task.next_action  # the executor still sees the request
