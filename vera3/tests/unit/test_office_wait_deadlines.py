"""Expired waits reach a real next-task pickup without a human unblock."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from office_wait_kit import KEY, _open, _pickup, _tick
from sqlalchemy import select
from vera_shared.db.models_room import (
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.room import owner_actions, questions, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio




async def test_unexpired_question_preserves_the_owner_decision(
    sqlite_db, monkeypatch
) -> None:
    fence = await _open(sqlite_db)
    await questions.ask(
        room="main",
        task_id=KEY[1],
        agent="claude",
        fencing_token=fence,
        question="Нужно решение",
    )
    now = utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        row.lease_until = now - timedelta(seconds=1)
        row.waiting_until = now + timedelta(hours=1)
    assert not await _tick(monkeypatch, now)
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, KEY)).status == "blocked"
        assert (await db.scalar(select(RoomTaskQuestionRow))).status == "open"


async def test_new_snooze_is_respected_after_an_older_wait_expires(
    sqlite_db, monkeypatch
) -> None:
    from vera_shared.room.owner_task_actions import snooze_by_owner

    await _open(sqlite_db)
    await snooze_by_owner(
        room="main", task_id=KEY[1], reason="позже", span=timedelta(hours=1)
    )
    now = utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        row.status = "blocked"
        row.lease_until = row.waiting_until = now - timedelta(seconds=1)
    assert not await _tick(monkeypatch, now)
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, KEY)).status == "blocked"


async def test_expiry_rolls_back_if_the_journal_cannot_be_written(
    sqlite_db, monkeypatch
) -> None:
    from vera_shared.room import wait_expiry

    fence = await _open(sqlite_db)
    await questions.ask(
        room="main",
        task_id=KEY[1],
        agent="claude",
        fencing_token=fence,
        question="Проверка",
    )
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        row.lease_until = row.waiting_until = utc_naive_now() - timedelta(seconds=1)
    monkeypatch.setattr(
        wait_expiry, "record_event", AsyncMock(side_effect=RuntimeError("journal"))
    )
    assert not await _tick(monkeypatch, utc_naive_now())
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        assert row.status == "blocked" and row.waiting_until is not None
        assert (await db.scalar(select(RoomTaskQuestionRow))).status == "open"


async def test_expired_pause_preserves_a_received_answer(
    sqlite_db, monkeypatch
) -> None:
    fence = await _open(sqlite_db)
    asked = await questions.ask(
        room="main",
        task_id=KEY[1],
        agent="claude",
        fencing_token=fence,
        question="Первый или второй?",
    )
    await questions.answer(room="main", task_id=KEY[1], qid=asked["qid"], text="Первый")
    await owner_actions.pause_by_owner(room="main", task_id=KEY[1], reason="позже")
    now = utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        row.lease_until = row.waiting_until = now - timedelta(seconds=1)
    assert await _tick(monkeypatch, now) == [KEY[1]]
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskQuestionRow, asked["qid"])).status == "answered"
    got = await tasks.claim(
        room="main", task_id=KEY[1], agent="codex", lease_seconds=60
    )
    assert got["answered_questions"][0]["answers"][0]["text"] == "Первый"


@pytest.mark.parametrize("state", ["question", "owner_pause"])
async def test_live_renewals_do_not_extend_an_expired_human_wait(
    sqlite_db, monkeypatch, state
) -> None:
    fence = await _open(sqlite_db)
    if state == "question":
        await questions.ask(
            room="main",
            task_id=KEY[1],
            agent="claude",
            fencing_token=fence,
            question="Нужно решение",
        )
    else:
        await owner_actions.pause_by_owner(room="main", task_id=KEY[1], reason="позже")
    now = utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        row.waiting_until = now - timedelta(seconds=1)
        row.lease_until = now + timedelta(hours=1)
    await _pickup(sqlite_db, monkeypatch, now)


async def test_an_ended_snooze_does_not_take_the_card_from_a_live_holder(
    sqlite_db, monkeypatch
) -> None:
    from vera_shared.room.owner_task_actions import snooze_by_owner

    await _open(sqlite_db)
    await snooze_by_owner(
        room="main", task_id=KEY[1], reason="позже", span=timedelta(hours=1)
    )
    now = utc_naive_now() + timedelta(hours=2)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, KEY)
        row.status, row.lease_until = "blocked", now + timedelta(hours=1)
        row.waiting_until = now - timedelta(seconds=1)
    assert not await _tick(monkeypatch, now)
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, KEY)).lease_holder == "claude"
