"""Отправка на живом Postgres: одно сообщение из двух карточек начинается один раз.

Замок `_one_at_a_time` (pg_advisory_xact_lock) существует только в Postgres, на SQLite он
пропускается, поэтому юнит-тесты его поломки не видят. Здесь два настоящих соединения.

Чтобы наложение было не делом случая, после чтения прежних попыток каждая транзакция ждёт:
без замка обе успевают прочитать «неясных попыток нет» и обе начинают отправку.
Чтобы тест упал, уберите из `_one_at_a_time` (vera_shared/office/outbound_owner.py)
вызов `db.execute(text("SELECT pg_advisory_xact_lock ..."))`.
"""
from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio
from sqlalchemy import select
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.office import outbound, outbound_message, outbound_owner
from vera_shared.office.outbound_message import DUET, Actor, Message, SendRefused
from vera_shared.room import tasks
from vera_shared.timeutil import utc_naive_now

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
ROOM = "main"
OWNER_ID = "123456"
SPEECH = "Напиши Ивану, что встреча в пять"
AUTHOR, CHECKER = Actor("claude", "dev"), Actor(DUET)
PAUSE_S = 0.5

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("RUN_INTEGRATION_TESTS"),
        reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("ROOM_NAMES", ROOM)
    monkeypatch.delenv("OFFICE_ROOM", raising=False)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", OWNER_ID)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def owner_card(get_session, suffix: str) -> str:
    """Карточка из голосового поручения самого владельца: его допуск проверяет `_agent_may`."""
    task_id = f"help-{suffix}"
    await tasks.open_task(room=ROOM, task_id=task_id, agent="vera", title="Голос", project="Vera",
                          paths=None)
    async with get_session() as db:
        db.add(VoiceCommandRow(command_id=suffix, task_id=task_id, instruction=SPEECH,
                               spoken_at=utc_naive_now(), confidence=0.99,
                               source={"guard": "own", "guard_version": 2}))
    return task_id


async def checked(task_id: str, message: Message) -> None:
    assert await outbound.prepare(ROOM, task_id, message, AUTHOR)
    await outbound.check(ROOM, task_id, message.key, message.digest, CHECKER, ok=True)


async def test_two_cards_cannot_start_the_same_message_together(pg_db, monkeypatch):
    digest = outbound_message.message_digest("email", "ivan@example.org", "Иван, встреча в пять")
    message = Message("k1", digest, "email", "Иван")
    first, second = await owner_card(pg_db, "one"), await owner_card(pg_db, "two")
    await checked(first, message)
    await checked(second, message)

    read_earlier = outbound_owner._uncertain

    async def read_then_wait(*args, **kwargs):
        found = await read_earlier(*args, **kwargs)
        await asyncio.sleep(PAUSE_S)  # окно, в которое без замка успевает вторая транзакция
        return found

    monkeypatch.setattr(outbound_owner, "_uncertain", read_then_wait)

    results = await asyncio.gather(
        outbound.start(ROOM, first, message.key, AUTHOR),
        outbound.start(ROOM, second, message.key, AUTHOR),
        return_exceptions=True)

    refused = [r for r in results if isinstance(r, SendRefused)]
    begun = [r for r in results if isinstance(r, dict)]
    assert len(begun) == 1, results
    assert [str(r) for r in refused] == ["earlier_attempt_unknown_owner_decides"], results
    async with pg_db() as db:
        steps = (await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == outbound_message.KIND).order_by(RoomTaskEventRow.id))).all()
    started = [e.task_id for e in steps if e.data["send"]["step"] == outbound_message.STARTED]
    assert started in ([first], [second])
