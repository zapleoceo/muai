"""Условие «прогон брокера не закрыт» и выборка повторов на живом Postgres: JSONB-пути и
вложенные exists работают там иначе, чем на SQLite."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_e4_synthetic import open_task, ready_executor  # noqa: E402

# Register the stored-run table before the PostgreSQL fixture creates the schema.
from vera_shared.room.wait_expiry import _expire_wait  # noqa: E402

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
BROKER = "broker-claude"
#: карточка → (события следа и освобождения, постановка не закрыта)
CASES: dict[str, tuple[tuple[tuple[str, int], ...], bool]] = {
    "none": ((), False),
    "submitting": ((("submitting", 1),), True),
    "refused": ((("submitting", 1), ("refused", 1), ("released", 1)), False),
    "started": ((("submitting", 1), ("started", 1), ("released", 1)), True),
    "settled": ((("started", 1), ("settled", 1), ("released", 1)), False),
    "unreleased": ((("started", 1), ("settled", 1)), True),
    "other-lease": ((("settled", 1), ("released", 2)), True),
    "checked": ((("started", 1), ("checked", 1)), False),
    "again": ((("settled", 1), ("released", 1), ("submitting", 2)), True),
}


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{BROKER}:primary,claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")  # здесь проверяется раздача оферами
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def _card(db, task_id: str, steps: tuple[tuple[str, int], ...]) -> None:
    from vera_shared.room.task_events import record_event

    await open_task(db, task_id)
    async with db() as s:
        for state, fencing in steps:
            released = state == "released"
            await record_event(
                s, room="main", task_id=task_id, kind="released" if released else "progress",
                agent=BROKER, fencing_token=fencing,
                data=None if released else {"broker_run": {"state": state, "key": "k",
                                                           "run_id": 101}})
        await s.commit()


async def _offer(db, task_id: str, handle: str, epoch: int) -> None:
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.timeutil import utc_naive_now

    async with db() as s:
        s.add(OfficeOfferRow(offer_id=f"o-{task_id}-{epoch}", room="main", task_id=task_id,
                             executor_id=handle.split("~")[0], round=1, offer_epoch=epoch,
                             state="accepted", accepted_fencing=1, expires_at=utc_naive_now()))
        await s.commit()


async def test_both_rules_agree_in_every_state(pg_db):
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.executors.broker_marks import has_live_mark, unresolved

    for task_id, (steps, _) in CASES.items():
        await _card(pg_db, task_id, steps)
    expected = {task_id for task_id, (_, is_open) in CASES.items() if is_open}
    async with pg_db() as s:
        assert set(await s.scalars(select(RoomTaskRow.task_id).where(has_live_mark()))) == expected
        assert {t for t in CASES if await unresolved(s, "main", t)} == expected


async def test_candidates_are_never_offered_or_unsettled_cards(pg_db):
    from vera_shared.office.dispatch import retry_repo
    from vera_shared.timeutil import utc_naive_now

    async def found(missed: bool = False) -> list[str]:
        async with pg_db() as s:
            return await retry_repo.candidates(s, "main", now=utc_naive_now(),
                                               projects=frozenset({"office"}), missed=missed)

    ordinary = await ready_executor()
    async with pg_db() as s:
        assert not await retry_repo.has_broker_executors(s)
    broker = await ready_executor(BROKER)
    async with pg_db() as s:
        assert await retry_repo.has_broker_executors(s)
    for task_id in ("started", "settled", "unreleased"):
        await _card(pg_db, task_id, CASES[task_id][0])
        await _offer(pg_db, task_id, ordinary, 1)
    # No broker executor has been asked yet: such cards wait for their own switch.
    assert await found() == []
    assert set(await found(missed=True)) == {"started", "settled", "unreleased"}
    for task_id in ("started", "settled", "unreleased"):
        await _offer(pg_db, task_id, broker, 2)
    assert set(await found()) == {"started", "unreleased"}


async def test_submitted_text_is_read_back_by_its_hash(pg_db):
    from vera_shared.office.executors.broker_marks import (
        card_sha,
        open_mark,
        submitted_card,
    )
    from vera_shared.room.task_events import record_event

    card = {"title": "Заголовок", "next_action": None, "note": "é"}
    await open_task(pg_db, "t1")
    async with pg_db() as s:
        for state, extra in (("submitting", {"card": card}), ("started", {})):
            await record_event(s, room="main", task_id="t1", kind="progress", agent=BROKER,
                               fencing_token=1, data={"broker_run": {
                                   "state": state, "key": "k", "card_sha": card_sha(card),
                                   **extra}})
        await s.commit()
    async with pg_db() as s:
        mark = await open_mark(s, "main", "t1")
        assert mark is not None and await submitted_card(s, mark) == card


@pytest.mark.parametrize("state", ["submitting", "started", "question", "owner", "dima", "holder_pause", "pause"])
async def test_expired_wait_respects_owner_pause(pg_db, state):
    from datetime import timedelta

    from vera_shared.db.models_room import (
        RoomTaskEventRow,
        RoomTaskQuestionRow,
        RoomTaskRow,
    )
    from vera_shared.office.executors.broker_marks import UNREAD_MAX_S, unresolved
    from vera_shared.room.owner_block import BY_OWNER, pause_state
    from vera_shared.room.owner_task_actions import continue_by_owner
    from vera_shared.room.task_events import record_event
    from vera_shared.timeutil import utc_naive_now

    now = utc_naive_now()
    steps = ((state, 1),) if state in {"submitting", "started"} else ()
    await _card(pg_db, "expired", steps)
    async with pg_db() as db:
        row = await db.get(RoomTaskRow, ("main", "expired"), with_for_update=True)
        row.status = "blocked"
        row.waiting_until = now - timedelta(seconds=1)
        if state in {"owner", "dima"}:
            row.waiting_decision_owner = state
        if state == "question":
            db.add(RoomTaskQuestionRow(room="main", task_id="expired", asked_by="claude",
                                       question="Проверка", status="open"))
        if state == "pause":
            row.auto_pickup, row.waiting_decision_owner = False, "owner"
            row.lease_until = row.next_checkpoint_at = now - timedelta(seconds=1)
        if state in {"pause", "holder_pause"}:
            actor = "owner" if state == "pause" else "holder"
            await record_event(db, room="main", task_id="expired", kind="paused",
                               agent="owner" if state == "pause" else "claude", data={"by": actor})
        await db.flush()
        if steps:
            assert not await _expire_wait(db, row, now + timedelta(minutes=76))
        after_timeout = now + timedelta(seconds=UNREAD_MAX_S + 60)
        assert await _expire_wait(db, row, after_timeout) is (state != "pause")
        if state == "pause":
            assert row.status == "blocked" and row.auto_pickup is False
            assert row.waiting_until == row.lease_until == row.next_checkpoint_at == now - timedelta(seconds=1)
            assert row.waiting_decision_owner == "owner"
            assert (await pause_state(db, "main", "expired"))[BY_OWNER]
            assert not list(await db.scalars(select(RoomTaskEventRow).where(
                RoomTaskEventRow.task_id == "expired",
                RoomTaskEventRow.kind.in_(("resumed", "watchdog_action", "lease_expired", "handoff_offer")),
            )))
        else:
            assert row.status == "open" and row.lease_holder is None
            assert row.waiting_decision_owner is None
        assert not await unresolved(db, "main", "expired")
        assert not await _expire_wait(db, row, after_timeout + timedelta(minutes=1))
        await db.commit()
    async with pg_db() as db:
        assert (await db.get(RoomTaskRow, ("main", "expired"))).status == (
            "blocked" if state == "pause" else "open")
    if state == "pause":
        continued = await continue_by_owner(room="main", task_id="expired", reason="продолжить")
        assert continued["status"] == "open" and continued["auto_pickup"] is True
