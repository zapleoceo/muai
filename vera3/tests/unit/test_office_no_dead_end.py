"""Expired waits reach a real next-task pickup without a human unblock."""

from __future__ import annotations

from datetime import timedelta

import pytest
from office_wait_kit import KEY, _open, _pickup, _tick
from sqlalchemy import select
from vera_shared.db.models_room import (
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office.executors.broker_marks import UNREAD_MAX_S, unresolved
from vera_shared.office.executors.broker_return_state import PickupReturns
from vera_shared.office.sla import sla_report
from vera_shared.room import owner_actions, questions, task_progress, tasks
from vera_shared.room.owner_block import owner_wait
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio




@pytest.mark.parametrize(
    "state",
    ["holder_pause", "owner_pause", "question", "owner", "dima"],
)
async def test_expired_wait_reaches_pickup(sqlite_db, monkeypatch, state) -> None:
    fence = await _open(sqlite_db)
    if state == "question":
        await questions.ask(
            room="main",
            task_id=KEY[1],
            agent="claude",
            fencing_token=fence,
            question="Нужна проверка PM",
        )
    elif state == "owner_pause":
        await owner_actions.pause_by_owner(room="main", task_id=KEY[1], reason="позже")
    elif state == "holder_pause":
        await task_progress.set_state(
            room="main",
            task_id=KEY[1],
            agent="claude",
            fencing_token=fence,
            state="paused",
            reason="проверить",
        )
    async with sqlite_db() as session:
        row = await session.get(RoomTaskRow, KEY)
        row.waiting_until = utc_naive_now() - timedelta(seconds=1)
        row.lease_until = row.waiting_until
        if state in {"owner", "dima"}:
            row.waiting_decision_owner = state
            assert owner_wait(row)
    await _pickup(sqlite_db, monkeypatch, utc_naive_now())
    if state == "question":
        async with sqlite_db() as session:
            question = await session.scalar(select(RoomTaskQuestionRow))
            assert question.status == "open" and question.ack_by is None


@pytest.mark.parametrize("state", ["owner_pause", "question"])
async def test_legacy_wait_without_timer_has_bounded_lifetime(
    sqlite_db, monkeypatch, state
) -> None:
    fence = await _open(sqlite_db)
    if state == "owner_pause":
        await owner_actions.pause_by_owner(room="main", task_id=KEY[1], reason="позже")
    if state == "question":
        await questions.ask(
            room="main",
            task_id=KEY[1],
            agent="claude",
            fencing_token=fence,
            question="Проверка",
        )
    await _pickup(sqlite_db, monkeypatch, utc_naive_now() + timedelta(hours=3))


@pytest.mark.parametrize("state", ["submitting", "started"])
async def test_abandoned_broker_mark_closes_and_reaches_pickup(
    sqlite_db, monkeypatch, state
) -> None:
    from vera_shared.room.task_events import record_event

    fence = await _open(sqlite_db)
    async with sqlite_db() as session:
        (await session.get(RoomTaskRow, KEY)).status = "blocked"
        await record_event(
            session,
            room="main",
            task_id=KEY[1],
            kind="claimed",
            agent="broker-codex",
            fencing_token=fence,
        )
        await record_event(
            session,
            room="main",
            task_id=KEY[1],
            kind="released",
            agent="broker-codex",
            fencing_token=fence,
            text="Неясный прогон",
            data={"status": "blocked"},
        )
        await record_event(
            session,
            room="main",
            task_id=KEY[1],
            kind="progress",
            agent="broker-codex",
            fencing_token=fence,
            data={"broker_run": {"state": state, "key": "deadline-run", "run_id": 9}},
        )
    await _pickup(sqlite_db, monkeypatch, utc_naive_now() + timedelta(seconds=UNREAD_MAX_S + 60))
    async with sqlite_db() as session:
        assert not await unresolved(session, *KEY)
        marks = list(
            await session.scalars(
                select(RoomTaskEventRow)
                .where(RoomTaskEventRow.kind == "progress")
                .order_by(RoomTaskEventRow.id)
            )
        )
        assert marks[-1].data["broker_run"]["state"] == "checked"


async def test_plain_block_is_requeued_without_a_dependency(
    sqlite_db, monkeypatch
) -> None:
    fence = await _open(sqlite_db)
    await tasks.release(
        room="main",
        task_id=KEY[1],
        agent="claude",
        fencing_token=fence,
        status="blocked",
        note="Исполнитель не смог продолжить",
    )
    await _pickup(sqlite_db, monkeypatch, utc_naive_now() + timedelta(minutes=2))


async def test_live_foreign_lease_is_not_replaced(sqlite_db, monkeypatch) -> None:
    await _open(sqlite_db)
    async with sqlite_db() as session:
        row = await session.get(RoomTaskRow, KEY)
        row.waiting_until = utc_naive_now() - timedelta(seconds=1)
        row.status = "blocked"
    assert not await _tick(monkeypatch, utc_naive_now())
    async with sqlite_db() as session:
        assert (await session.get(RoomTaskRow, KEY)).lease_holder == "claude"


async def test_rework_count_does_not_close_pickup() -> None:
    past = PickupReturns(rework=True, reworks=100)
    assert past.refusal("broker-codex", utc_naive_now()) is None
    assert "100" in past.rework_brief().brief


async def test_capture_target_is_one_minute() -> None:
    assert sla_report([15, 59, 60, 61]).within_target == 3



async def test_owner_question_stays_open_ten_hours_and_answer_reaches_current_holder(
    sqlite_db, monkeypatch
) -> None:
    from vera_shared.db.models_room import RoomMessageRow

    fence = await _open(sqlite_db)
    asked = await questions.ask(
        room=KEY[0], task_id=KEY[1], agent="claude", fencing_token=fence,
        question="Какое решение владельца?",
    )
    await _pickup(sqlite_db, monkeypatch, utc_naive_now() + timedelta(hours=10))
    async with sqlite_db() as session:
        q = await session.get(RoomTaskQuestionRow, asked["qid"])
        assert q.status == "open" and q.ack_by is None
        row = await session.get(RoomTaskRow, KEY)
        assert row.lease_holder == "codex"
        fence = row.fencing_token
    answered, changed = await questions.answer(
        room=KEY[0], task_id=KEY[1], qid=asked["qid"], text="Продолжай так", require_open=True,
    )
    assert changed and answered["status"] == "answered"
    async with sqlite_db() as session:
        message = await session.scalar(select(RoomMessageRow).where(
            RoomMessageRow.message_id.startswith("task-a-"),
        ))
        assert message.task_id == KEY[1] and message.to_agent == "codex"
        assert "Продолжай так" in message.body
    await questions.ack(
        room=KEY[0], task_id=KEY[1], qid=asked["qid"], agent="codex", fencing_token=fence,
    )
    async with sqlite_db() as session:
        q = await session.get(RoomTaskQuestionRow, asked["qid"])
        assert q.status == "acked" and q.ack_by == "codex"

@pytest.mark.parametrize("count,minutes", [(1, 1), (2, 2), (3, 4), (5, 16), (6, 30), (8, 30)])
async def test_repeated_obstacle_waits_then_reaches_pickup(
    sqlite_db, monkeypatch, count, minutes
) -> None:
    now = utc_naive_now()
    await _open(sqlite_db)
    async with sqlite_db() as session:
        row = await session.get(RoomTaskRow, KEY)
        row.status, row.lease_holder, row.lease_until = "blocked", None, None
        row.fencing_token = count
        for fence in range(1, count + 1):
            session.add(RoomTaskEventRow(
                room=KEY[0], task_id=KEY[1], kind="released", agent="claude",
                fencing_token=fence, text="Нет доступа к ресурсу", at=now,
                data={"status": "blocked"},
            ))
    assert await _tick(monkeypatch, now + timedelta(seconds=30)) == []
    assert await _tick(monkeypatch, now + timedelta(minutes=minutes, seconds=-1)) == []
    async with sqlite_db() as session:
        row = await session.get(RoomTaskRow, KEY)
        assert row.waiting_until == now + timedelta(minutes=minutes)
        assert len(row.steps) == (1 if count >= 3 else 0)
        if count >= 3:
            assert "Нет доступа к ресурсу" in row.steps[0]["text"] and not row.steps[0]["done"]
    await _pickup(sqlite_db, monkeypatch, now + timedelta(minutes=minutes, seconds=1))


async def test_changed_obstacle_starts_with_one_minute(sqlite_db, monkeypatch) -> None:
    now = utc_naive_now()
    await _open(sqlite_db)
    async with sqlite_db() as session:
        row = await session.get(RoomTaskRow, KEY)
        row.status, row.lease_holder, row.lease_until = "blocked", None, None
        for fence, reason in enumerate(["Нет доступа"] * 3 + ["Ошибка сборки"], 1):
            session.add(RoomTaskEventRow(
                room=KEY[0], task_id=KEY[1], kind="blocked", agent="claude",
                fencing_token=fence, text=reason, at=now,
            ))
    assert await _tick(monkeypatch, now + timedelta(seconds=30)) == []
    async with sqlite_db() as session:
        row = await session.get(RoomTaskRow, KEY)
        assert row.waiting_until == now + timedelta(minutes=1) and not row.steps
    await _pickup(sqlite_db, monkeypatch, now + timedelta(minutes=1, seconds=1))


async def test_new_question_after_requeue_starts_its_own_wait(sqlite_db, monkeypatch) -> None:
    from vera_shared.room import task_queue
    from vera_shared.room.task_errors import TaskBusy

    fence = await _open(sqlite_db)
    await questions.ask(room=KEY[0], task_id=KEY[1], agent="claude", fencing_token=fence,
                        question="Первый вопрос")
    await _pickup(sqlite_db, monkeypatch, utc_naive_now() + timedelta(hours=10))
    async with sqlite_db() as session:
        row = await session.get(RoomTaskRow, KEY)
        fence = row.fencing_token
    asked = await questions.ask(room=KEY[0], task_id=KEY[1], agent="codex", fencing_token=fence,
                                question="Новый вопрос")
    async with sqlite_db() as session:
        row = await session.get(RoomTaskRow, KEY)
        row.lease_until = utc_naive_now() - timedelta(seconds=1)
        prior = await session.scalar(select(RoomTaskEventRow).where(
            RoomTaskEventRow.data["action"].as_string() == "pm_requeue",
        ).order_by(RoomTaskEventRow.id.desc()).limit(1))
        (await session.get(RoomTaskQuestionRow, asked["qid"])).asked_at = prior.at
    with pytest.raises(TaskBusy, match="owner_question"):
        await tasks.claim(room=KEY[0], task_id=KEY[1], agent="claude", lease_seconds=60)
    assert await task_queue.next_task(room=KEY[0], agent="claude", project="muai",
                                      lease_seconds=60, session=None, account=None) is None
    async with sqlite_db() as session:
        assert (await session.get(RoomTaskQuestionRow, asked["qid"])).status == "open"


async def test_open_question_does_not_prevent_later_block_retry(sqlite_db, monkeypatch) -> None:
    from vera_shared.room.task_attention import attention_map

    fence = await _open(sqlite_db)
    asked = await questions.ask(
        room=KEY[0], task_id=KEY[1], agent="claude", fencing_token=fence,
        question="Решение владельца?",
    )
    await _pickup(sqlite_db, monkeypatch, utc_naive_now() + timedelta(hours=10))
    async with sqlite_db() as session:
        row = await session.get(RoomTaskRow, KEY)
        fence = row.fencing_token
        label = (await attention_map(session, [row], utc_naive_now()))[KEY]
        assert label.state == "in_progress" and not label.question_with
    await tasks.release(
        room=KEY[0], task_id=KEY[1], agent="codex", fencing_token=fence,
        status="blocked", note="Нет доступа к ресурсу",
    )
    await _pickup(sqlite_db, monkeypatch, utc_naive_now() + timedelta(minutes=2))
    async with sqlite_db() as session:
        assert (await session.get(RoomTaskQuestionRow, asked["qid"])).status == "open"
