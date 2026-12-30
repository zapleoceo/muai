"""Department work resumes after quota, routing or interrupted reads."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console import studio_broker
from dashboard.console.department import api, mcp, routing, store, worker
from test_department import DUTY, EVENT, broker
from test_department_sending import Crash

__all__ = ["broker"]
pytestmark = pytest.mark.asyncio


async def test_unmatched_event_is_assigned_by_tick(broker):
    event = await api.receive(api.Incoming(**EVENT))
    await worker.tick(schedule=False)
    unchanged = await store.require(event["id"])
    assert unchanged["state"] == "unmatched" and len(unchanged["trace"]) == len(event["trace"])
    await api.save_duty("late", api.Duty(**DUTY))
    await worker.tick(schedule=False)
    await worker.tick(schedule=False)
    assert (await store.require(event["id"]))["state"] == "done"
    assert len(broker[0].calls) == 1


@pytest.mark.parametrize("first_post", [False, True])
async def test_quota_waits_then_repeats_without_button(broker, monkeypatch, first_post):
    fake, _ = broker
    await api.save_duty("duty", api.Duty(**DUTY))
    event = await api.receive(api.Incoming(**EVENT))
    if first_post:
        submit = studio_broker.submit
        monkeypatch.setattr(studio_broker, "submit", AsyncMock(side_effect=studio_broker.BrokerError(
            429, "Квота", status=429)))
    else:
        await worker.tick(schedule=False)
        detail = studio_broker.job_detail
        monkeypatch.setattr(studio_broker, "job_detail", AsyncMock(return_value={
            "status": "error", "error_code": "quota_exhausted", "retry_at": "2099-01-01T00:00:00Z"}))
    await worker.tick(schedule=False)
    row = await store.require(event["id"])
    assert row["state"] == "queued" and row.get("due") and not row.get("error")
    assert row.get("broken", 0) == 0
    before = len(fake.calls)
    await worker.tick(schedule=False)
    assert len(fake.calls) == before
    monkeypatch.setattr(studio_broker, "submit" if first_post else "job_detail", submit if first_post else detail)
    await store.save({**row, "due": None})
    await worker.tick(schedule=False)
    await worker.tick(schedule=False)
    assert (await store.require(event["id"]))["state"] == "done"


async def test_interrupted_read_resumes_remaining_actions_with_same_ticket(broker, monkeypatch):
    _, answers = broker
    await api.save_grants(DUTY["agent"], api.Grants(rev=0, tools=["office.queue"], documents=[]))
    await api.save_duty("duty", api.Duty(**DUTY))
    event = await api.receive(api.Incoming(**EVENT))
    answers[1] = {"actions": [{"tool": "office.queue", "args": {}}, {"tool": "office.queue", "args": {}}]}
    call = AsyncMock(side_effect=Crash())
    monkeypatch.setattr(mcp, "call", call)
    await worker.tick(schedule=False)
    with pytest.raises(Crash):
        await worker.tick(schedule=False)
    row = await store.require(event["id"])
    ticket = call.call_args.args[2]
    assert len(row["pending_actions"]) == 2
    await store.save({**row, "at": (datetime.now(UTC) - timedelta(minutes=4)).isoformat()})
    call.side_effect, call.return_value = None, {"items": []}
    for _ in range(3):
        await worker.tick(schedule=False)
    final = await store.require(event["id"])
    assert final["state"] == "done" and [a["status"] for a in final["actions"]] == ["done", "done"]
    assert call.call_args_list[1].args[2] == ticket
    assert call.call_args_list[2].args[2] != ticket


async def test_one_failed_batch_cannot_interrupt_the_other(broker, monkeypatch, caplog):
    await api.save_duty("a", api.Duty(**DUTY))
    await api.save_duty("b", api.Duty(**{**DUTY, "kind": "custom", "agent": "staff-luna"}))
    first = await api.receive(api.Incoming(**EVENT))
    second = await api.receive(api.Incoming(**{**EVENT, "kind": "custom", "external_id": "other"}))
    release, finished = asyncio.Event(), asyncio.Event()
    advance = worker._advance

    async def batch(rows):
        if rows[0]["id"] == first["id"]:
            release.set()
            raise RuntimeError("batch unavailable")
        await release.wait()
        await asyncio.sleep(0)
        await advance(rows)
        finished.set()

    monkeypatch.setattr(worker, "_advance", batch)
    await worker.tick(schedule=False)
    assert finished.is_set() and (await store.require(second["id"]))["state"] == "running"
    assert "Department batch failed" in caplog.text


async def test_scheduled_unmatched_retains_its_duty(broker, monkeypatch):
    duty = await api.save_duty("scheduled", api.Duty(**{**DUTY, "source": "schedule", "kind": "daily", "time": "12:30"}))
    roster = routing.plans.roster
    monkeypatch.setattr(routing.plans, "roster", AsyncMock(return_value={}))
    event = await routing.accept("schedule", "daily", "slot", {"scheduled_at": duty["next"]}, fixed=duty)
    assert event["state"] == "unmatched"
    monkeypatch.setattr(routing.plans, "roster", roster)
    await worker.tick(schedule=False)
    assert (await store.require(event["id"]))["agent"] == DUTY["agent"]


async def test_unconfirmed_write_with_pending_actions_is_never_replayed(broker, monkeypatch):
    await api.save_duty("duty", api.Duty(**DUTY))
    event = await api.receive(api.Incoming(**EVENT))
    event = await store.require(event["id"])
    write = {"tool": "office.create_task", "args": {}, "status": "executing"}
    await store.save({**event, "state": "executing", "actions": [write], "pending_actions": [write],
                      "at": (datetime.now(UTC) - timedelta(minutes=4)).isoformat()})
    call = AsyncMock()
    monkeypatch.setattr(mcp, "call", call)
    await worker.tick(schedule=False)
    row = await store.require(event["id"])
    assert row["state"] == "failed" and row["actions"][0]["status"] == "unconfirmed"
    call.assert_not_awaited()
