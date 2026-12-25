"""An input that needs no executor ends in the receipt with its result and never reaches the Office."""
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import dispatch, jobs, rapid, repo
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from test_inbox_agent import agent as model
from test_inbox_continuity import setup_inbox
from test_inbox_dispatch import add, event
from test_inbox_recovery import lease
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow

pytestmark = pytest.mark.asyncio


async def test_own_result_closes_the_input_without_a_card(sqlite_db):
    at = await setup_inbox()
    await add(sqlite_db, event(1, received_at=at))
    agent = AsyncMock(return_value={"route": "memory", "outcome": "Встреча перенесена на среду"})
    receipt = await rapid.process_event(await lease(1), agent=agent)
    stored = await st.require(repo.RECEIPT, "1")
    assert receipt is None and stored["decision"] == "memory" and not stored["task_id"]
    assert stored["reason"] == "Агент: Встреча перенесена на среду" and not stored.get("review")
    assert (await st.require(jobs.INPUT, "1"))["state"] == "decided"
    async with sqlite_db() as db:
        assert not list(await db.scalars(select(RoomTaskRow)))
        assert not list(await db.scalars(select(RoomMessageRow)))


def _legacy(monkeypatch, **verdict):
    """The reserve path with a real model answer, so its own routing is under test.

    Exists only after a rollback: tests that use it are marked inbox_legacy."""
    monkeypatch.setattr(dispatch, "chat_async", model(lambda _: {
        "action": "new_task", "needs_executor": False, "result": "Черновик: да, подходит", **verdict}))


@pytest.mark.inbox_legacy
async def test_reserve_reply_keeps_waiting_for_the_owner(sqlite_db, monkeypatch):
    at = await setup_inbox()
    await add(sqlite_db, event(1, received_at=at))
    _legacy(monkeypatch, route="reply")
    await rapid.process_event(await lease(1))
    stored = await st.require(repo.RECEIPT, "1")
    assert (stored["decision"], stored["dispatcher_reaction"]) == ("memory", "reply_needed")
    assert stored["reason"] == "Агент: Черновик: да, подходит" and not stored["task_id"]


@pytest.mark.inbox_legacy
@pytest.mark.parametrize(("route", "signal"), [("finance", None), ("tech", None), ("ops", "anomaly")])
async def test_money_code_and_alarms_always_get_an_executor(sqlite_db, monkeypatch, route, signal):
    at = await setup_inbox()
    source = event(1, received_at=at)
    if signal:
        source.triage_metadata = {**source.triage_metadata, "signals": [{"type": signal}]}
    await add(sqlite_db, source)
    _legacy(monkeypatch, route=route)
    await rapid.process_event(await lease(1))
    stored = await st.require(repo.RECEIPT, "1")
    assert stored["decision"] == "action" and stored["task_id"]


@pytest.mark.inbox_legacy
async def test_changed_rules_turn_an_own_result_into_a_question(sqlite_db, monkeypatch):
    at = await setup_inbox()
    await add(sqlite_db, event(1, received_at=at))
    _legacy(monkeypatch, route="ops")
    monkeypatch.setattr(rapid.gate, "current", AsyncMock(return_value=False))
    await rapid.process_event(await lease(1))
    stored = await st.require(repo.RECEIPT, "1")
    assert stored["review"] and stored["dispatcher_reaction"] == "needs_owner"
