"""Срочная задача: тихое принятие, эскалация dot, напоминание, один держатель.

Часы подменены: `track_help(send, now)` получает время аргументом.
"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from bot_telegram import help_worker, voice_worker
from gateway.voice_command import accept_voice_command
from vera_shared.room import tasks
from vera_shared.room.tasks import TaskBusy
from vera_shared.voice_help.policy import about_it_step, project_for
from vera_shared.voice_help.tracking import CLOSED, ESCALATE, LOST, TAKEN, next_step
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


def uses_db(test):
    """Асинхронный тест на SQLite-фикстуре. Метка asyncio — только на async-тестах."""
    return pytest.mark.asyncio(pytest.mark.usefixtures("sqlite_db")(test))
TASK = "help-vc-help1"


@pytest.fixture(autouse=True)
def _test_room(monkeypatch):
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)
    help_worker._checks.clear()


async def _opened() -> tuple[Recorder, object]:
    await accept_voice_command(help_cmd(), x_internal_secret=SECRET)
    rec = Recorder()
    with patch.object(voice_worker, "ask_brain", AsyncMock(return_value=answer())), \
         patch.object(voice_worker, "save_event", AsyncMock()):
        await voice_worker.process_one(rec, OWNER)
    rec.sent.clear()
    return rec, (await queue_row("vc-help1")).task_opened_at


@uses_db
async def test_silent_escalation_without_timer_reminder():
    rec, opened = await _opened()
    assert await help_worker.track_help(rec, opened + timedelta(minutes=4)) == 0
    assert await help_worker.track_help(rec, opened + timedelta(minutes=5)) == 1
    assert rec.sent == []
    esc = [m for m in await messages_in(ROOM) if m.to_agent == "dot"]
    assert len(esc) == 1 and (esc[0].status, esc[0].task_id) == ("request", TASK)
    assert await help_worker.track_help(rec, opened + timedelta(minutes=6)) == 0
    assert await help_worker.track_help(rec, opened + timedelta(minutes=20)) == 0
    assert rec.sent == []
    assert await help_worker.track_help(rec, opened + timedelta(minutes=40)) == 0
    row = await queue_row("vc-help1")
    assert row.escalated_at and not row.reminded_at and row.help_state == "escalated"
    await hand_to(ROOM, TASK, "codex")
    assert await help_worker.track_help(rec, opened + timedelta(minutes=41)) == 1
    assert rec.sent == []


@uses_db
async def test_taken_is_recorded_silently_without_escalation():
    rec, opened = await _opened()
    await hand_to(ROOM, TASK, "claude")
    assert await help_worker.track_help(rec, opened + timedelta(minutes=1)) == 1
    assert await help_worker.track_help(rec, opened + timedelta(minutes=30)) == 0
    assert rec.sent == []
    assert [m for m in await messages_in(ROOM) if m.to_agent == "dot"] == []
    assert (await queue_row("vc-help1")).taken_by == "claude"


async def _attest(task_id: str) -> None:
    from vera_shared.db.engine import get_session
    from vera_shared.room.task_events import record_event

    async with get_session() as s:
        await record_event(s, room=ROOM, task_id=task_id, kind="delegated_attestation",
                           agent="dot")


@uses_db
async def test_attested_live_claim_by_dot_is_taken_once_without_escalation():
    rec, opened = await _opened()
    await _attest(TASK)
    await tasks.claim(room=ROOM, task_id=TASK, agent="dot", lease_seconds=900)
    assert await help_worker.track_help(rec, opened + timedelta(minutes=6)) == 1
    assert await help_worker.track_help(rec, opened + timedelta(minutes=30)) == 0
    assert rec.sent == []
    assert [m for m in await messages_in(ROOM) if m.to_agent == "dot"] == []


@uses_db
async def test_attested_expired_claim_is_not_taken():
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.timeutil import utc_naive_now
    from vera_shared.voice_help.tracking import task_holder

    await _opened()
    await _attest(TASK)
    await tasks.claim(room=ROOM, task_id=TASK, agent="dot", lease_seconds=900)
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (ROOM, TASK))
        row.lease_until = utc_naive_now() - timedelta(seconds=5)
    assert (await task_holder(ROOM, TASK))[0] is None


@uses_db
async def test_non_attested_claim_without_accept_is_not_taken():
    from vera_shared.voice_help.tracking import task_holder

    await _opened()
    await tasks.claim(room=ROOM, task_id=TASK, agent="dot", lease_seconds=900)
    assert (await task_holder(ROOM, TASK))[0] is None


@uses_db
async def test_second_executor_is_refused():
    """Одновременный захват — в tests/integration/test_voice_help_pg.py: на SQLite
    `FOR UPDATE` пуст, и гонку там не воспроизвести. Здесь — последовательный:
    задачу держит один, второй получает TaskBusy, держатель и токен прежние."""
    await _opened()
    first = await tasks.claim(room=ROOM, task_id=TASK, agent="claude", lease_seconds=900)
    with pytest.raises(TaskBusy):
        await tasks.claim(room=ROOM, task_id=TASK, agent="codex", lease_seconds=900)
    [task] = await tasks_in(ROOM)
    assert (task.lease_holder, task.fencing_token) == ("claude", first["fencing_token"])


def test_next_step_rules():
    m = timedelta(minutes=1)
    assert next_step("opened", 1 * m, "x", "in_progress") == TAKEN
    assert next_step("opened", 4 * m, None, "open") is None
    assert next_step("opened", 5 * m, None, "open") == ESCALATE
    assert next_step("escalated", 19 * m, None, "open") is None
    assert next_step("escalated", 20 * m, None, "open") is None
    assert next_step("reminded", 60 * m, None, "open") is None
    assert next_step("opened", 1 * m, None, "cancelled") == CLOSED
    assert next_step("opened", 1 * m, None, None) == CLOSED
    assert next_step("taken", 1 * m, None, "in_progress") == LOST
    assert next_step("taken", 1 * m, "x", "in_progress") == TAKEN
    assert next_step("taken", 1 * m, None, "done") == CLOSED
    # Карточка не ждёт исполнителя (сдана, ждёт срока, владельца, другого агента): ни пропажи, ни повышения.
    assert next_step("taken", 1 * m, None, "blocked", free=False) is None
    assert next_step("opened", 9 * m, None, "open", free=False) is None
    assert next_step("taken", 1 * m, None, "done", free=False) == CLOSED


async def _lease_lapsed(task_id: str) -> None:
    """Исполнитель пропал: аренда истекла, держатель в строке остался."""
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.timeutil import utc_naive_now

    async with get_session() as s:
        card = await s.get(RoomTaskRow, (ROOM, task_id))
        card.lease_until = utc_naive_now() - timedelta(seconds=5)


async def _escalations() -> list[str]:
    return sorted(m.message_id for m in await messages_in(ROOM)
                  if m.to_agent == "dot" and "-escalate" in m.message_id)


@uses_db
async def test_lost_executor_returns_the_request_to_waiting_and_the_count_starts_again():
    from vera_shared.voice_help.owner_notice import KEY as NOTICE
    from vera_shared.voice_help.queue_state import WAIT_FROM, WAIT_ROUND

    rec, opened = await _opened()
    await hand_to(ROOM, TASK, "claude")
    assert await help_worker.track_help(rec, opened + timedelta(minutes=1)) == 1
    assert (await queue_row("vc-help1")).help_state == "taken"
    await _lease_lapsed(TASK)
    lost = opened + timedelta(minutes=10)
    assert await help_worker.track_help(rec, lost) == 1
    row = await queue_row("vc-help1")
    assert (row.help_state, row.source[WAIT_ROUND], row.source[WAIT_FROM]) == ("opened", 1, lost.isoformat())
    # Десять минут с открытия уже прошли, но ожидание новое: до повышения срочности снова пять минут.
    assert await help_worker.track_help(rec, lost + timedelta(minutes=4)) == 0
    assert await _escalations() == []
    assert await help_worker.track_help(rec, lost + timedelta(minutes=5)) == 1
    assert await _escalations() == [f"{TASK}-escalate-1"]
    assert rec.sent == [] and not (await queue_row("vc-help1")).source.get(NOTICE)


@uses_db
async def test_another_executor_after_the_loss_makes_the_request_taken_again():
    rec, opened = await _opened()
    await hand_to(ROOM, TASK, "claude")
    await help_worker.track_help(rec, opened + timedelta(minutes=1))
    await _lease_lapsed(TASK)
    await help_worker.track_help(rec, opened + timedelta(minutes=2))
    assert (await queue_row("vc-help1")).help_state == "opened"
    await hand_to(ROOM, TASK, "codex")
    assert await help_worker.track_help(rec, opened + timedelta(minutes=3)) == 1
    row = await queue_row("vc-help1")
    assert (row.help_state, row.taken_by) == ("taken", "codex")
    assert await help_worker.track_help(rec, opened + timedelta(minutes=30)) == 0
    assert rec.sent == [] and await _escalations() == []


@uses_db
async def test_urgency_is_raised_once_per_wait_even_after_a_loss():
    rec, opened = await _opened()
    assert await help_worker.track_help(rec, opened + timedelta(minutes=5)) == 1
    await hand_to(ROOM, TASK, "claude")
    await help_worker.track_help(rec, opened + timedelta(minutes=6))
    await _lease_lapsed(TASK)
    lost = opened + timedelta(minutes=8)
    await help_worker.track_help(rec, lost)
    for minute in (5, 6, 7, 30, 120):
        await help_worker.track_help(rec, lost + timedelta(minutes=minute))
    assert await _escalations() == [f"{TASK}-escalate", f"{TASK}-escalate-1"]
    assert (await queue_row("vc-help1")).help_state == "escalated" and rec.sent == []


async def _taken_by_claude() -> tuple[Recorder, object, int]:
    rec, opened = await _opened()
    await hand_to(ROOM, TASK, "claude")
    assert await help_worker.track_help(rec, opened + timedelta(minutes=1)) == 1
    [card] = await tasks_in(ROOM)
    return rec, opened, card.fencing_token


async def _release(agent: str, token: int, status: str, review: str | None = None) -> None:
    from vera_shared.room.task_lifecycle import release

    await release(room=ROOM, task_id=TASK, agent=agent, fencing_token=token, status=status, review=review)


async def _handed_for_review(token: int) -> None:
    """Сдана на проверку: `blocked`, держателя нет."""
    await _release("claude", token, "blocked", review="PR #1")


async def _waits_for_ci(token: int) -> None:
    from vera_shared.room.task_wait import wait

    await wait(room=ROOM, task_id=TASK, agent="claude", fencing_token=token,
               until_seconds=3600, reason="ждёт CI по PR #1")
    await _lease_lapsed(TASK)


async def _asks_owner(token: int) -> None:
    from vera_shared.room.questions import ask

    await ask(room=ROOM, task_id=TASK, agent="claude", fencing_token=token, question="Какой срок?")
    await _lease_lapsed(TASK)


async def _offered_to_another(token: int) -> None:
    from vera_shared.room import handoff

    await handoff.offer(room=ROOM, task_id=TASK, agent="claude", fencing_token=token, to_agent="codex")
    await _lease_lapsed(TASK)


@pytest.mark.parametrize("hand_in", [_handed_for_review, _waits_for_ci, _asks_owner, _offered_to_another])
@uses_db
async def test_handed_in_work_without_a_holder_is_not_a_loss(hand_in):
    from vera_shared.voice_help.owner_notice import KEY as NOTICE
    from vera_shared.voice_help.queue_state import WAIT_ROUND

    rec, opened, token = await _taken_by_claude()
    await hand_in(token)
    for minute in (2, 10, 30, 120):
        assert await help_worker.track_help(rec, opened + timedelta(minutes=minute)) == 0
    row = await queue_row("vc-help1")
    assert row.help_state == "taken" and WAIT_ROUND not in (row.source or {})
    assert rec.sent == [] and await _escalations() == [] and not (row.source or {}).get(NOTICE)


@uses_db
async def test_card_returned_to_the_queue_makes_the_request_wait_again():
    from vera_shared.voice_help.queue_state import WAIT_ROUND

    rec, opened, token = await _taken_by_claude()
    await _release("claude", token, "open")
    assert await help_worker.track_help(rec, opened + timedelta(minutes=2)) == 1
    row = await queue_row("vc-help1")
    assert (row.help_state, row.source[WAIT_ROUND]) == ("opened", 1) and rec.sent == []


@uses_db
async def test_no_urgency_after_a_return_when_the_work_is_handed_in_meanwhile():
    rec, opened, token = await _taken_by_claude()
    await _release("claude", token, "open")
    lost = opened + timedelta(minutes=2)
    assert await help_worker.track_help(rec, lost) == 1
    # Карточку взяли без передачи и сдали на проверку: строка ещё `opened`, но исполнителя искать незачем.
    taken = await tasks.claim(room=ROOM, task_id=TASK, agent="codex", lease_seconds=900)
    await _release("codex", taken["fencing_token"], "blocked", review="PR #2")
    for minute in (5, 6, 30):
        assert await help_worker.track_help(rec, lost + timedelta(minutes=minute)) == 0
    assert await _escalations() == [] and rec.sent == []
    assert (await queue_row("vc-help1")).help_state == "opened"


@pytest.mark.parametrize(("app", "window", "project"), [
    ("Code.exe", "myAI — vera3", "Vera"),
    (None, None, "Vera"),
    ("chrome.exe", "SIN-4792 — Jira", "Vera"),  # окно IT STEP не мешает завести карточку
    ("Telegram.exe", "Веранда — финансы", "veranda"),
])
def test_project_routing(app, window, project):
    assert project_for(app, window) == project


@pytest.mark.parametrize(("text", "work"), [
    ("Выключи звук на ноутбуке, где сейчас открыта Jira", False),
    ("Выключи звук на ноутбуке, на котором открыта джира.", False),
    ("Пока Jira открыта, выключи экран", False),
    ("Выключи звук там, где у меня открыто окно с Jira", False),
    ("Заведи задачу в Jira", True),
    ("Закрой Jira", True),
    ("Где открыта Jira, там закрой задачу", True),
    ("Выключи звук, где открыта Jira, и закрой SIN-12", True),
    ("На ноутбуке, где открыта Jira, посмотри бюджет Sintegrum", True),
    ("Найди, где открыта вакансия в Jira", True),
    ("Проверь, где в Jira открыта ошибка", True),
])
def test_open_work_window_is_a_place_not_a_topic(text, work):
    assert about_it_step(text) is work


@uses_db
async def test_one_failing_row_does_not_stop_the_pass():
    rec, opened = await _opened()
    await accept_voice_command(help_cmd("vc-help2"), x_internal_secret=SECRET)
    with patch.object(voice_worker, "ask_brain", AsyncMock(return_value=answer())),          patch.object(voice_worker, "save_event", AsyncMock()):
        await voice_worker.process_one(rec, OWNER)
    real = help_worker.escalate
    calls = []

    async def flaky(*, task_id: str, wait_round: int = 0) -> None:
        calls.append(task_id)
        if len(calls) == 1:
            raise RuntimeError("комната недоступна")
        await real(task_id=task_id, wait_round=wait_round)
    with patch.object(help_worker, "escalate", flaky):
        assert await help_worker.track_help(rec, opened + timedelta(minutes=30)) == 1
    assert len(calls) == 2
