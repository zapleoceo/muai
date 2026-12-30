"""Предварительный ответ Веры сразу + проверка/дополнение исполнителем (решение 06.12.2026).

Закрепляем: подтверждённый владелец получает ответ Веры одним сообщением до задачи;
задача всё равно уходит исполнителю и несёт этот ответ; `CONFIRM_MARK` закрывает
без второго сообщения, иной текст — одно дополнение; неподтверждённый источник —
без предварительного ответа; повтор и рестарт не шлют второй раз.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from bot_telegram import (
    help_worker,
    preliminary,
    result_sender,
    voice_failures,
    voice_open,
    voice_step,
)
from bot_telegram.brain import BrainAnswer, BrainError
from bot_telegram.owner_notices import deliver_notices
from bot_telegram.result_sender import NOT_FRESH
from dashboard.office_voice_delivery import DELIVERED, voice_delivery_phase
from gateway.voice_command import accept_voice_command
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.room import tasks
from vera_shared.room.jira_only import JIRA_NOTICE
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.preliminary import (
    ANSWER,
    CONFIRM_MARK,
    CONFIRMED_OUTCOME,
    HANDOFF,
    NEUTRAL_ACK,
    confirmable,
    confirms_preliminary,
    handoff_text,
    preliminary_note,
)
from vera_shared.voice_help.quick_route import (
    QUICK_DECLINE,
    quick_declined,
    quick_question,
)
from vera_shared.voice_help.send_policy import REPEAT_NOTE
from vera_shared.voice_help.status_read import voice_status_for_task
from voice_help_kit import (
    OWNER,
    ROOM,
    SECRET,
    Recorder,
    help_cmd,
    messages_in,
    queue_row,
    tasks_in,
)

QUESTION = "17 в квадрате сколько"
TASK = "help-vc-q1"
NOW = datetime.now(UTC).replace(tzinfo=None)


def uses_db(test):
    return pytest.mark.asyncio(pytest.mark.usefixtures("sqlite_db")(test))


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)


def _brain(raw: str = "17² = 289.") -> AsyncMock:
    return AsyncMock(return_value=BrainAnswer(raw=raw, provider="p", cost_usd=0.0,
                                              n_results=0, n_history=0))


async def _open(instruction: str = QUESTION, quick: AsyncMock | None = None,
                send: Recorder | None = None, **kw) -> tuple[Recorder, AsyncMock, AsyncMock]:
    await accept_voice_command(help_cmd("vc-q1", instruction=instruction, **kw),
                               x_internal_secret=SECRET)
    rec, quick, memory = send or Recorder(), quick or _brain(), AsyncMock()
    with patch.object(preliminary, "ask_brain", quick), \
         patch.object(voice_step, "ask_brain", memory):
        await voice_step.process_one(rec, OWNER)
    return rec, quick, memory


async def _done(note: str, owner_result: str | None = None) -> None:
    held = await tasks.claim(room=ROOM, task_id=TASK, agent="dot", lease_seconds=900)
    await tasks.release(room=ROOM, task_id=TASK, agent="dot",
                        fencing_token=held["fencing_token"], status="done", note=note,
                        owner_result=owner_result)


@pytest.mark.parametrize(("text", "quick"), [
    (QUESTION, True), ("Срочно: сколько будет 12 умножить на 7", True),
    ("что такое фотосинтез", True), ("переведи на английский доброе утро", True),
    ("корень из 144", True), ("упал деплой бота, посмотри логи", False),
    ("напиши Паше что опоздаю", False), ("какой курс доллара", False),
    ("какая погода", False), ("что мы решили про сайт", False),
    ("переведи 100 гривен Кате", False), ("сколько стоит биткоин", False),
    ("какое сегодня число", False), ("спроси у dot что с задачей", False),
    ("x" * 200 + "?", False), ("", False),
])
def test_quick_classifier_only_shapes_the_preliminary(text, quick):
    assert quick_question(text) is quick


def test_markers():
    assert confirms_preliminary(f"  {CONFIRM_MARK}\nвсё верно")
    assert not confirms_preliminary(f"Дополнение. {CONFIRM_MARK}") and not confirms_preliminary("")
    assert quick_declined(QUICK_DECLINE) and quick_declined("  ") and not quick_declined("289")
    assert not confirmable({}) and not confirmable({"preliminary": "x"})
    sent = {"kind": ANSWER, "state": "sent", "message_id": 5, "text": "289"}
    assert confirmable({"preliminary": sent})
    assert not confirmable({"preliminary": {**sent, "kind": HANDOFF}})
    assert not confirmable({"preliminary": {**sent, "state": "unknown"}})
    assert CONFIRM_MARK in preliminary_note(sent) and "289" in preliminary_note(sent)
    assert "owner_result" in preliminary_note(sent)
    assert "owner_result" in preliminary_note({**sent, "kind": HANDOFF})
    assert "не годится" in preliminary_note({**sent, "state": "unknown"})
    assert preliminary_note(None) == ""


@uses_db
async def test_quick_question_answered_first_then_task_carries_answer():
    rec, quick, memory = await _open()
    assert rec.sent == ["17² = 289."]
    quick.assert_awaited_once()
    assert quick.await_args.kwargs == {"quick": True}
    memory.assert_not_awaited()
    row = await queue_row("vc-q1")
    prelim = row.source["preliminary"]
    assert (prelim["kind"], prelim["state"], prelim["message_id"]) == (ANSWER, "sent", 1)
    assert "delivery" not in row.source and row.answered_at is None
    [task] = await tasks_in(ROOM)
    assert "17² = 289." in task.next_action and CONFIRM_MARK in task.next_action
    assert task.auto_pickup and row.help_state == "opened"
    status = await voice_status_for_task(ROOM, TASK)
    assert status["preliminary"] == {"kind": ANSWER, "state": "sent", "receipt": "1",
                                     "confirmed": False}


@uses_db
async def test_confirmation_closes_without_second_message():
    _, _, _ = await _open()
    await _done(f"{CONFIRM_MARK}\nпроверил: 289")
    out = Recorder()
    row = await queue_row("vc-q1")
    await help_worker.track_help(out, row.task_opened_at + timedelta(minutes=1))
    await help_worker.track_help(out, row.task_opened_at + timedelta(minutes=2))
    assert out.sent == []
    row = await queue_row("vc-q1")
    assert (row.help_state, row.status) == ("closed", "done")
    assert row.source["execution_outcome"] == CONFIRMED_OUTCOME and "delivery" not in row.source
    now = datetime.now(UTC)
    assert voice_delivery_phase(row.help_state, row.status, row.source, now,
                                verified_source=True) == DELIVERED


@uses_db
async def test_supplement_is_one_more_message():
    await _open()
    await _done("Сверил калькулятором", owner_result="Дополнение: 17³ = 4913.")
    out = Recorder()
    row = await queue_row("vc-q1")
    await help_worker.track_help(out, row.task_opened_at + timedelta(minutes=1))
    await help_worker.track_help(out, row.task_opened_at + timedelta(minutes=2))
    assert len(out.sent) == 1 and out.sent[0].startswith("✅ Дополнение: 17³ = 4913.\n\n№")
    row = await queue_row("vc-q1")
    assert row.help_state == "closed" and row.source["delivery"]["state"] == "sent"


@uses_db
async def test_confirmation_of_a_handoff_is_told_as_a_neutral_closing():
    rec, quick, _ = await _open("упал деплой бота, посмотри логи")
    quick.assert_not_awaited()
    assert rec.sent == [handoff_text("упал деплой бота, посмотри логи")]
    await _done(CONFIRM_MARK)
    out = Recorder()
    row = await queue_row("vc-q1")
    await help_worker.track_help(out, row.task_opened_at + timedelta(minutes=1))
    [text] = out.sent
    assert "закрыта. Подробности в карточке." in text and CONFIRM_MARK not in text
    assert (await queue_row("vc-q1")).help_state == "closed"


@pytest.mark.parametrize("brain", [
    _brain(QUICK_DECLINE), AsyncMock(side_effect=BrainError("HTTP 500")),
    AsyncMock(side_effect=httpx.ReadTimeout("slow")),
])
@uses_db
async def test_decline_or_failure_falls_back_to_handoff(brain):
    rec, _, _ = await _open(quick=brain)
    assert rec.sent == [handoff_text(QUESTION)]
    assert (await queue_row("vc-q1")).source["preliminary"]["kind"] == HANDOFF


@uses_db
async def test_uncertain_source_gets_no_preliminary():
    rec, quick, memory = await _open(doubts=["blind"])
    quick.assert_not_awaited()
    memory.assert_not_awaited()
    assert "preliminary" not in (await queue_row("vc-q1")).source
    assert rec.sent == []  # вопрос об авторстве доставляет Офис


@uses_db
async def test_restart_does_not_resend_preliminary():
    rec, quick, _ = await _open()
    row = await queue_row("vc-q1")
    with patch.object(preliminary, "ask_brain", quick):
        await voice_open.open_and_notify(rec, row, row.created_at, OWNER)
    assert rec.sent == ["17² = 289."] and quick.await_count == 1


class TelegramBadRequest(Exception):
    pass


class Broken(Recorder):
    def __init__(self, exc: Exception) -> None:
        super().__init__()
        self.exc = exc

    async def __call__(self, html: str, plain: str) -> int:
        raise self.exc


@pytest.mark.parametrize(("exc", "state"), [
    (TelegramBadRequest("bad"), "error"), (httpx.ReadTimeout("lost"), "unknown"),
])
@uses_db
async def test_send_failure_is_recorded_and_task_still_opens(exc, state):
    await _open(send=Broken(exc))
    row = await queue_row("vc-q1")
    assert row.source["preliminary"]["state"] == state and row.task_id == TASK
    [task] = await tasks_in(ROOM)
    assert "не годится" in task.next_action


ACTION = "упал деплой бота, посмотри логи"


@uses_db
async def test_open_jira_window_does_not_lose_the_command():
    """23.12.2026: открытая задача Jira IT STEP давала JiraOnly, поручение пропадало."""
    rec, _, _ = await _open(ACTION, app="chrome.exe",
                            window_title="[SINOS-1] Задача - ITStep - Google Chrome")
    [task] = await tasks_in(ROOM)
    assert (task.task_id, task.project) == (TASK, "Vera")
    assert rec.sent == [NEUTRAL_ACK] and "лог" not in task.title


JIRA_WINDOW = {"app": "chrome.exe", "window_title": "[SINOS-1] Задача - ITStep - Google Chrome"}


async def _make_work() -> None:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (ROOM, TASK))
        row.refs = [*row.refs, {"kind": "jira", "ref": "X-1"}]


@uses_db
async def test_personal_request_in_a_jira_window_is_answered_to_the_end():
    rec, quick, _ = await _open(**JIRA_WINDOW)  # a plain question, Vera's brain still stays silent
    quick.assert_not_awaited()
    [task] = await tasks_in(ROOM)
    assert rec.sent == [NEUTRAL_ACK] and "не годится" in task.next_action
    assert QUESTION in task.next_action and "289" not in task.next_action and task.auto_pickup
    await _done("посчитал", owner_result="17 в квадрате это 289.")
    for minute in (0, 1):
        await help_worker.track_help(rec, NOW + timedelta(minutes=minute))
    assert len(rec.sent) == 2 and rec.sent[1].startswith("✅ 17 в квадрате это 289.")
    assert (await queue_row("vc-q1")).help_state == "closed"


@pytest.mark.parametrize("done", [False, True])
@pytest.mark.parametrize("window", [{}, JIRA_WINDOW])
@uses_db
async def test_a_card_that_became_work_sends_one_neutral_notice(window, done):
    rec, _, _ = await _open(ACTION, **window)
    before, posted = list(rec.sent), len(await messages_in(ROOM))
    if done:
        await _done("поправил деплой", owner_result="Деплой бота поправлен.")
    await _make_work()
    for minute in (0, 1, 9):
        await help_worker.track_help(rec, NOW + timedelta(minutes=minute))
        await voice_failures.notify_failed(rec)
    assert not await voice_step.process_one(rec, OWNER)
    assert rec.sent == [*before, JIRA_NOTICE]
    assert "Деплой бота поправлен" not in str([m.body for m in (await messages_in(ROOM))[posted:]])
    row = await queue_row("vc-q1")
    assert (row.help_state, row.status, row.instruction) == ("closed", "done", "")


@uses_db
async def test_the_card_is_read_again_right_before_sending():
    """The card becomes work after the result text is ready and the send is already reserved."""
    await _open(ACTION)
    await _done("поправил", owner_result="Деплой бота поправлен.")
    reserve = result_sender.reserve_result

    async def late(command_id, now):
        held = await reserve(command_id, now)
        await _make_work()
        return held

    out = Recorder()
    with patch.object(result_sender, "reserve_result", late):
        await help_worker.track_help(out, NOW)
    await help_worker.track_help(out, NOW + timedelta(minutes=1))
    assert out.sent == [JIRA_NOTICE]


@uses_db
async def test_a_rejected_notice_is_retried_and_stays_neutral():
    await _open(ACTION)
    await _make_work()
    await help_worker.track_help(Broken(TelegramBadRequest("bad")), NOW)
    assert (await queue_row("vc-q1")).help_state == "result_error"
    out = Recorder()
    for minute in (1, 2):
        await help_worker.track_help(out, NOW + timedelta(minutes=minute))
    assert out.sent == [JIRA_NOTICE]


@pytest.mark.parametrize(("exc", "again"), [
    (TelegramBadRequest("bad"), True), (httpx.ReadTimeout("lost"), False)])
@uses_db
async def test_it_step_notice_is_repeated_plainly_after_a_refusal_and_marked_after_a_timeout(exc, again):
    await _open("заведи в джире задачу", send=Broken(exc))
    out = Recorder()
    assert not await voice_step.process_one(out, OWNER) and out.sent == []
    for minutes in (2, 3):
        await deliver_notices(out, utc_naive_now() + timedelta(minutes=minutes))
    assert out.sent == [JIRA_NOTICE if again else REPEAT_NOTE + JIRA_NOTICE]
    assert (await queue_row("vc-q1")).status == "done" and await tasks_in(ROOM) == []


@pytest.mark.parametrize("text", [
    "заведи в джире задачу про отчёт", "проверь SINOS-1", "напиши в ит степ про отчёт",
])
@uses_db
async def test_it_step_command_stays_out_of_the_room(text):
    rec, quick, _ = await _open(text, app="Code.exe", window_title="myAI")
    quick.assert_not_awaited()
    assert rec.sent == [JIRA_NOTICE]
    assert await tasks_in(ROOM) == [] and await messages_in(ROOM) == []
    row = await queue_row("vc-q1")
    assert (row.status, row.task_id) == ("done", None) and row.answered_at is not None


@uses_db
async def test_handoff_notice_waits_for_the_task():
    seen: list[int] = []

    class Watching(Recorder):
        async def __call__(self, html: str, plain: str) -> int:
            seen.append(len(await tasks_in(ROOM)))
            return await super().__call__(html, plain)

    await _open(ACTION, send=Watching())
    assert seen == [1]
    prelim = (await queue_row("vc-q1")).source["preliminary"]
    assert (prelim["kind"], prelim["state"], prelim["message_id"]) == (HANDOFF, "sent", 1)


@uses_db
async def test_no_handoff_notice_when_the_task_was_not_created():
    broken = AsyncMock(side_effect=RuntimeError("room"))
    with patch.object(voice_open, "open_help_task", broken):
        rec, _, _ = await _open(ACTION)
    assert rec.sent == [] and await tasks_in(ROOM) == []
    row = await queue_row("vc-q1")
    assert row.source["preliminary"]["state"] == "error" and row.task_id is None
    await voice_open.open_and_notify(rec, row, row.created_at, OWNER)
    assert rec.sent == [handoff_text(ACTION)] and len(await tasks_in(ROOM)) == 1


VERANDA = "Что сегодня на веранде? Какие события"


def _fresh(at: datetime, **over) -> str:
    data = {"answer": "Сегодня вечер живой музыки, начало в 19:00.", "available": True,
            "checked_at": at.isoformat(), "as_of": at.isoformat(),
            "source_url": "https://veranda.my/ru/", "rate_type": "официальная афиша", **over}
    return "FRESH_FACTS_V1\n" + json.dumps(data, ensure_ascii=False)


async def _deliver(note: str, instruction: str = VERANDA, *, wipe: bool = False) -> Recorder:
    await _open(instruction)
    await _done(note)
    if wipe:
        async with get_session() as s:
            (await s.get(VoiceCommandRow, "vc-q1")).instruction = ""
    out = Recorder()
    await help_worker.track_help(out, NOW)
    await help_worker.track_help(out, NOW + timedelta(seconds=1))
    return out


@pytest.mark.parametrize("wipe", [False, True])
@uses_db
async def test_fresh_contract_detected_by_body_not_by_instruction(wipe):
    out = await _deliver(_fresh(NOW.replace(tzinfo=UTC)), wipe=wipe)
    assert out.sent == ["Сегодня вечер живой музыки, начало в 19:00.\n\n"
                        "Источник: https://veranda.my/ru/"]
    assert (await queue_row("vc-q1")).help_state == "closed"


@uses_db
async def test_stale_facts_are_sent_with_an_honest_remark():
    out = await _deliver(_fresh(NOW.replace(tzinfo=UTC) - timedelta(hours=2)))
    [text] = out.sent
    assert NOT_FRESH in text and "FRESH_FACTS" not in text and "{" not in text
    assert (await queue_row("vc-q1")).help_state == "closed"


@pytest.mark.parametrize("note", [
    f"Проверил.\n{CONFIRM_MARK}", 'FRESH_FACTS_V1 {"answer": "x"}', "Итог:\n  FRESH_FACTS_V1",
])
@uses_db
async def test_protocol_marker_never_reaches_owner(note):
    out = await _deliver(note)
    [text] = out.sent
    assert CONFIRM_MARK not in text and "FRESH_FACTS" not in text and "Проверил" not in text
    assert (await queue_row("vc-q1")).help_state == "closed"


@uses_db
async def test_quick_answer_with_marker_falls_back_to_handoff():
    rec, _, _ = await _open(quick=_brain(f"{CONFIRM_MARK}\n289"))
    assert rec.sent == [handoff_text(QUESTION)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("instruction", "answer"), [
    ("Вера, который сейчас час?", "Сейчас 00:01 (UTC+0700)."),
    ("Какая сегодня дата?", "Сегодня 31.12.2026 (UTC+0700)."),
])
async def test_local_clock_answers_without_brain(instruction: str, answer: str) -> None:
    with patch.object(preliminary, "utc_naive_now", return_value=datetime(2026, 12, 30, 17, 1)), \
        patch.object(preliminary, "ask_brain", new_callable=AsyncMock) as brain:
        assert await preliminary.compose_preliminary(instruction, OWNER) == (ANSWER, answer)
        brain.assert_not_awaited()


@uses_db
async def test_incident_phrase_uses_trusted_wake_and_existing_receipt(monkeypatch):
    from asyncio import Event

    ready = Event()
    monkeypatch.setattr(voice_open.dispatch_wake, "ready", ready)
    rec, brain, _ = await _open("который час")
    brain.assert_not_awaited()
    assert ready.is_set()
    assert len(rec.sent) == 1 and rec.sent[0].startswith("Сейчас ")
    assert confirmable((await queue_row("vc-q1")).source)
