"""Ворота новой аренды, recover/start и закрытие вопроса на живом Postgres (PR-B1).

На SQLite нет `FOR UPDATE SKIP LOCKED` и настоящих блокировок строк: гонки и SQL-фильтр
`next` по незакрытым вопросам проверяются здесь. Локально:
docker run -p 5433:5432 -e POSTGRES_PASSWORD=test pgvector/pgvector:pg16
"""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta

import pytest
import pytest_asyncio
from vera_shared.timeutil import utc_naive_now

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
R = "main"
PROOF = {"stop_source": "process_absent_observed", "effects": "none_known",
         "residual_risk_ack": True, "run_ref": "run-1"}
PICK = {"room": R, "project": None, "lease_seconds": 60, "session": None, "account": None}


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models, models_room  # noqa: F401
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def expire(get_session, task_id: str) -> None:
    from vera_shared.db.models_room import RoomTaskRow
    async with get_session() as s:
        (await s.get(RoomTaskRow, (R, task_id))).lease_until = \
            utc_naive_now() - timedelta(seconds=5)


async def test_next_sql_filter_skips_only_an_open_question(pg_db):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import questions, task_queue, tasks

    get_session = pg_db
    for tid in ("open-q", "answered-q", "free"):
        await tasks.open_task(room=R, task_id=tid, agent="claude", title=tid, paths=None,
                              auto_pickup=True, priority=1 if tid != "free" else 3)
    for tid in ("open-q", "answered-q"):
        tok = (await tasks.claim(room=R, task_id=tid, agent="claude", lease_seconds=600)
               )["fencing_token"]
        qid = (await questions.ask(room=R, task_id=tid, agent="claude", fencing_token=tok,
                                   question="?"))["qid"]
        if tid == "answered-q":
            await questions.answer(room=R, task_id=tid, qid=qid, text="да")
        async with get_session() as s:  # легаси-правка: status=open, вопрос остался
            row = await s.get(RoomTaskRow, (R, tid))
            row.status, row.lease_holder, row.lease_until = "open", None, None
            row.auto_pickup = True
    got = await task_queue.next_task(agent="codex", **PICK)
    assert got["task_id"] == "answered-q" and got["answered_questions"][0]["answers"][0]["text"] == "да"
    assert (await task_queue.next_task(agent="codex", **PICK))["task_id"] == "free"
    assert await task_queue.next_task(agent="codex", **PICK) is None


async def test_racing_answers_requeue_the_card_once(pg_db):
    from sqlalchemy import func, select
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.room import questions, task_queue, tasks

    get_session = pg_db
    tok = (await tasks.claim(room=R, task_id="rq", agent="claude", lease_seconds=600)
           )["fencing_token"]
    qids = [(await questions.ask(room=R, task_id="rq", agent="claude", fencing_token=tok,
                                 question=f"q{n}?"))["qid"] for n in range(2)]
    await expire(get_session, "rq")
    await asyncio.gather(*[questions.answer(room=R, task_id="rq", qid=qid, text="a")
                           for qid in (*qids, *qids)])
    async with get_session() as s:
        assert await s.scalar(select(func.count()).select_from(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == "rq", RoomTaskEventRow.kind == "unblocked")) == 1
        row = await s.get(RoomTaskRow, (R, "rq"))
        assert (row.status, row.priority) == ("open", 1)
    got = await task_queue.next_task(agent="codex", **PICK)
    assert got["task_id"] == "rq" and [q["qid"] for q in got["answered_questions"]] == qids
    assert await task_queue.next_task(agent="codex", **PICK) is None


async def test_concurrent_claims_with_gate_give_exactly_one_lease(pg_db):
    from vera_shared.room import tasks

    await tasks.open_task(room=R, task_id="race", agent="claude", title="r", paths=None)
    results = await asyncio.gather(*[
        tasks.claim(room=R, task_id="race", agent=f"a{i}", lease_seconds=600)
        for i in range(6)], return_exceptions=True)
    won = [r for r in results if isinstance(r, dict)]
    assert len(won) == 1 and all(isinstance(r, tasks.TaskBusy) for r in results if r not in won)
    assert won[0]["fencing_token"] == 1


async def test_recover_then_claim_race_keeps_one_lease_without_extra_start(pg_db):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import recovery, tasks

    get_session = pg_db
    tok = (await tasks.claim(room=R, task_id="rc", agent="claude", lease_seconds=600)
           )["fencing_token"]
    await expire(get_session, "rc")
    recover = recovery.recover(room=R, task_id="rc", expected_fencing_token=tok, **PROOF)
    claims = [tasks.claim(room=R, task_id="rc", agent=f"a{i}", lease_seconds=600)
              for i in range(4)]
    out = await asyncio.gather(recover, *claims, return_exceptions=True)
    leases = [r for r in out[1:] if isinstance(r, dict)]
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (R, "rc"))
        assert len(leases) == 1
        assert (row.lease_holder, row.fencing_token) == (leases[0]["lease_holder"], leases[0]["fencing_token"])
        assert all(isinstance(r, tasks.TaskBusy) for r in out[1:] if r is not leases[0])
        if not isinstance(out[0], dict):  # claim выиграл блокировку раньше: recover отказан
            assert isinstance(out[0], tasks.StaleLease | recovery.RecoverRefused)


async def test_recover_claim_ack_flow_on_postgres(pg_db):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import questions, recovery, tasks

    get_session = pg_db
    tok = (await tasks.claim(room=R, task_id="flow", agent="claude", lease_seconds=600)
           )["fencing_token"]
    qid = (await questions.ask(room=R, task_id="flow", agent="claude", fencing_token=tok,
                               question="?"))["qid"]
    await questions.answer(room=R, task_id="flow", qid=qid, text="да")
    await expire(get_session, "flow")
    await recovery.recover(room=R, task_id="flow", expected_fencing_token=tok, **PROOF)
    got = await tasks.claim(room=R, task_id="flow", agent="codex", lease_seconds=60)
    assert got["answered_questions"][0]["qid"] == qid
    await questions.ack(room=R, task_id="flow", qid=qid, agent="codex",
                        fencing_token=got["fencing_token"])
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (R, "flow"))
        assert row.status == "in_progress"


async def _racing(get_session, first, second) -> tuple[list, object]:
    """Два перехода одной карточки разом. → (чем кончился каждый, строка карточки)."""
    from vera_shared.db.models_room import RoomTaskRow

    done = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 20)
    async with get_session() as s:
        return done, await s.get(RoomTaskRow, (R, "race"))


async def _held_card(get_session) -> int:
    from vera_shared.room import tasks

    await tasks.open_task(room=R, task_id="race", agent="claude", title="race", paths=None, auto_pickup=True)
    return (await tasks.claim(room=R, task_id="race", agent="claude", lease_seconds=600))["fencing_token"]


@pytest.mark.parametrize("finish", ["done", "cancelled"])
async def test_a_finished_card_is_never_returned_to_the_queue(pg_db, finish):
    from vera_shared.room import owner_task_actions, task_cancel, tasks
    from vera_shared.room.task_errors import StaleLease, TaskBusy

    token = await _held_card(pg_db)
    await expire(pg_db, "race")
    end = (tasks.release(room=R, task_id="race", agent="claude", fencing_token=token, status="done")
           if finish == "done" else
           task_cancel.cancel(room=R, task_id="race", agent="claude", fencing_token=token, reason="не нужно"))
    done, row = await _racing(
        pg_db, end, owner_task_actions.continue_by_owner(room=R, task_id="race", reason="дальше"))
    assert row.lease_holder is None and row.lease_until is None
    if isinstance(done[0], BaseException):  # владелец успел раньше: опоздавший держатель получил отказ
        assert isinstance(done[0], (StaleLease, TaskBusy)) and row.status == "open"
    else:  # закрыта она уже насовсем, в каком бы порядке ни прошли
        assert row.status == finish


async def test_a_new_holder_and_a_return_to_the_queue_do_not_mix(pg_db):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import tasks
    from vera_shared.room.transitions import By, return_to_queue

    token = await _held_card(pg_db)
    await expire(pg_db, "race")

    async def back():
        async with pg_db() as s:
            row = await s.get(RoomTaskRow, (R, "race"), with_for_update=True)
            if row.lease_until and row.lease_until > utc_naive_now():
                return "занята"
            return return_to_queue(row, by=By.WATCHDOG, now=utc_naive_now())

    done, row = await _racing(
        pg_db, tasks.claim(room=R, task_id="race", agent="codex", lease_seconds=600), back())
    assert not isinstance(done[0], BaseException) and done[1] in ("in_progress", "занята")
    assert (row.status, row.lease_holder, row.fencing_token) == ("in_progress", "codex", token + 1)


async def test_ten_hour_question_stays_open_and_new_holder_receives_answer(pg_db):
    from sqlalchemy import select
    from vera_shared.db.models_room import (
        RoomMessageRow,
        RoomTaskQuestionRow,
        RoomTaskRow,
    )
    from vera_shared.room import questions, task_queue, tasks
    from vera_shared.room.wait_expiry import _expire_wait

    await tasks.open_task(room=R, task_id="late", agent="claude", title="Late owner answer",
                          auto_pickup=True, paths=None)
    token = (await tasks.claim(room=R, task_id="late", agent="claude", lease_seconds=60))["fencing_token"]
    qid = (await questions.ask(room=R, task_id="late", agent="claude", fencing_token=token,
                               question="Owner decision?"))["qid"]
    async with pg_db() as db:
        row = await db.get(RoomTaskRow, (R, "late"), with_for_update=True)
        assert await _expire_wait(db, row, utc_naive_now() + timedelta(hours=10))
        assert (await db.get(RoomTaskQuestionRow, qid)).status == "open"
    taken = await task_queue.next_task(agent="codex", **PICK)
    assert taken["task_id"] == "late"
    await questions.answer(room=R, task_id="late", qid=qid, text="Continue", require_open=True)
    async with pg_db() as db:
        message = await db.scalar(select(RoomMessageRow).where(
            RoomMessageRow.room == R, RoomMessageRow.task_id == "late",
            RoomMessageRow.message_id.startswith("task-a-"),
        ))
        assert message.to_agent == "codex" and "Continue" in message.body
