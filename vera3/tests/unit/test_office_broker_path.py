"""The whole way of a card on the server: PM chooses a model, a run starts, the Broker names the model that
answered; a card returned for lack of quota goes to the executor of another subscription."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from office_e4_synthetic import open_task
from sqlalchemy import select
from test_office_broker_executor import PRINCIPAL, FakeBroker, _ready, env  # noqa: F401
from test_office_broker_model import CATALOG, OPUS, _launch, chosen  # noqa: F401
from test_office_broker_recovery import _grant, _task
from test_office_broker_resume import OTHER, _other
from test_office_self_pickup_broker import pickup  # noqa: F401
from vera_shared.db.models import UsageLogRow
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.office.executors.broker_faults import FAULT_LIMIT

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("answered", [OPUS, "claude-sonnet-5-6"])
async def test_the_journal_keeps_the_choice_and_the_receipt_the_model_that_answered(
        sqlite_db, env, chosen, answered) -> None:  # noqa: F811
    chosen("opus", "astra")
    broker = FakeBroker()
    broker.catalog = CATALOG
    ex, _, _ = await _launch(sqlite_db, broker)
    broker.emit(101, "usage", input_tokens=10, output_tokens=5, cache_read_tokens=0, cache_write_tokens=0,
                cache_in_input=True, model=answered, account_id="owner")
    broker.emit(101, "run.completed", final_text="готово")
    await ex.pump()
    async with sqlite_db() as s:
        events = await s.scalars(select(RoomTaskEventRow).order_by(RoomTaskEventRow.id))
        marks = {m["state"]: m for e in events if (m := (e.data or {}).get("broker_run"))}
        (receipt,) = await s.scalars(select(UsageLogRow).where(UsageLogRow.workflow == "office-run"))
    assert marks["settled"]["model"] == {"chosen": "opus", "launched": OPUS, "why": None}
    assert receipt.receipt_key == f"run:{marks['settled']['run_id']}"  # the two are read together by this key
    assert receipt.meter["served"] == answered


async def test_a_card_returned_by_the_quota_is_taken_by_another_subscription(
        sqlite_db, pickup, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{PRINCIPAL}:primary,{OTHER}:primary")
    empty, full = FakeBroker(), FakeBroker()
    ex = await _ready(sqlite_db, empty)
    other = await _other(full)
    await _grant(PRINCIPAL, OTHER)
    await open_task(sqlite_db, "t1")
    await ex.tick()
    assert (await _task(sqlite_db)).lease_holder == PRINCIPAL and len(empty.submitted) == 1
    reset = datetime.now(UTC) + timedelta(hours=3)
    empty.emit(101, "run.failed", error_class="quota_exhausted", message="m", reset_at=reset.isoformat())
    await ex.pump()
    assert (await _task(sqlite_db)).status == "open"
    await open_task(sqlite_db, "t2")  # nobody has returned this one
    assert await ex._pick() is None  # its subscription is empty until the reset, for any card
    assert await other._pick() == "accepted"
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder) == ("in_progress", OTHER)
    assert (len(empty.submitted), [r.model for r in full.submitted]) == (1, ["gpt-6.1-sol"])


async def test_a_card_waits_in_the_queue_while_both_subscriptions_are_empty(
        sqlite_db, pickup, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{PRINCIPAL}:primary,{OTHER}:primary")
    claude, codex = FakeBroker(), FakeBroker()
    ex = await _ready(sqlite_db, claude)
    other = await _other(codex)
    await _grant(PRINCIPAL, OTHER)
    await open_task(sqlite_db, "t1")
    reset = datetime.now(UTC) + timedelta(hours=3)
    for executor, broker in ((other, codex), (ex, claude)):  # Codex runs out first, Claude takes the card
        assert await executor._pick() == "accepted"
        broker.emit(101, "run.failed", error_class="quota_exhausted", message="m", reset_at=reset.isoformat())
        await executor.pump()
    assert await ex._pick() is None and await other._pick() is None
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder, len(codex.submitted), len(claude.submitted)) == ("open", None, 1, 1)
    async with sqlite_db() as s:  # the reset has come: the pause of the return is over too
        for event in await s.scalars(select(RoomTaskEventRow)):
            event.at -= timedelta(hours=3)
        await s.commit()
    other._quota_until = datetime.now(UTC) - timedelta(seconds=1)
    assert await other._pick() == "accepted"
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder, len(codex.submitted)) == ("in_progress", OTHER, 2)


async def test_a_card_whose_process_is_killed_is_tried_three_times_with_pauses(sqlite_db, pickup) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    for number in range(1, FAULT_LIMIT + 1):
        assert await ex._pick() == "accepted"
        broker.emit(100 + number, "run.failed", error_class="cli_killed", message="codex exited -9")
        await ex.pump()
        assert len(broker.submitted) == number and ex._faults.held(datetime.now(UTC)) == frozenset()
        if number < FAULT_LIMIT:
            assert (await _task(sqlite_db)).status == "open"
            assert await ex._pick() is None  # no second run at once
            async with sqlite_db() as s:
                for event in await s.scalars(select(RoomTaskEventRow)):
                    event.at -= timedelta(minutes=5)
                await s.commit()
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder) == ("blocked", None)
    assert "не хватает памяти" in task.note
    assert await ex._pick() is None
