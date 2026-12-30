"""Studio quota, source outages and timeout cancellation preserve autonomous progress."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from dashboard.console import studio_broker
from dashboard.console.studio_team import api, engine, scheduler, sources
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from test_department_sending import Broker
from test_studio_scheduler_resilience import SUBMIT, _plan, broker

__all__ = ["broker"]
pytestmark = pytest.mark.asyncio
COLLECT = sources.collect


async def ready() -> st.Row:
    plan = await _plan()
    return await engine.enqueue(plan, str(uuid4()), "manual")


async def release(row: st.Row) -> None:
    await st.put("run", row["id"], {**row, "due": None,
                                   "updated": (datetime.now(UTC) - timedelta(minutes=4)).isoformat()})


@pytest.mark.parametrize("first_post", [False, True])
async def test_quota_without_model_list_waits_then_finishes(broker, monkeypatch, first_post):
    row = await ready()
    submit, detail = studio_broker.submit, studio_broker.job_detail
    tickets = []

    async def send(*args, **kwargs):
        tickets.append(args[4])
        return await submit(*args, **kwargs)

    monkeypatch.setattr(studio_broker, "submit", send)
    if first_post:
        monkeypatch.setattr(studio_broker, "resolve_model", AsyncMock(side_effect=studio_broker.BrokerError(
            429, "Квота", status=429)))
    else:
        await scheduler.advance_runs()
        monkeypatch.setattr(studio_broker, "job_detail", AsyncMock(return_value={
            "status": "error", "error_code": "quota_exhausted"}))
    await scheduler.advance_runs()
    current = await st.require("run", row["id"])
    assert current["state"] == "queued" and current["due"]
    await scheduler.advance_runs()
    assert (await st.require("run", row["id"]))["retries"] == 1
    monkeypatch.setattr(studio_broker, "resolve_model", broker.resolve_model)
    monkeypatch.setattr(studio_broker, "job_detail", detail)
    await release(current)
    await scheduler.advance_runs()
    await scheduler.advance_runs()
    assert (await st.require("run", row["id"]))["state"] == "done"
    if not first_post:
        assert len(set(tickets)) == 2


@pytest.mark.parametrize("status", [None, 502])
async def test_source_failure_before_post_requeues_then_finishes(broker, monkeypatch, status):
    row = await ready()
    collect = sources.collect
    error = OSError("network down") if status is None else HTTPException(status, "source unavailable")
    monkeypatch.setattr(sources, "collect", AsyncMock(side_effect=error))
    await scheduler.advance_runs()
    current = await st.require("run", row["id"])
    assert current["state"] == "queued" and not broker.calls
    await scheduler.advance_runs()
    assert (await st.require("run", row["id"]))["retries"] == 1
    monkeypatch.setattr(sources, "collect", collect)
    await release(current)
    await scheduler.advance_runs()
    await scheduler.advance_runs()
    assert (await st.require("run", row["id"]))["state"] == "done" and len(broker.calls) == 1


async def test_uncertain_submission_keeps_exact_request_and_job(broker, monkeypatch):
    transport = Broker()
    monkeypatch.setattr(studio_broker, "request", transport.request)
    monkeypatch.setattr(studio_broker, "submit", SUBMIT)
    row = await ready()
    transport.lost, transport.fail = True, [studio_broker.BrokerError(502, "network")]
    await scheduler.advance_runs()
    current = await st.require("run", row["id"])
    assert current["state"] == "sending" and len(transport.jobs) == 1
    await release(current)
    transport.lost = False
    await scheduler.advance_runs()
    assert (await st.require("run", row["id"]))["jobs"] == [1]
    assert transport.posts[0] == transport.posts[1] and len(transport.jobs) == 1


@pytest.mark.parametrize("cancel_fails", [False, True])
async def test_timeout_cancels_broker_and_retries_failed_cancellation(broker, monkeypatch, cancel_fails):
    row = await ready()
    await scheduler.advance_runs()
    row = await st.require("run", row["id"])
    await st.put("run", row["id"], {**row, "updated": (datetime.now(UTC) - timedelta(hours=4)).isoformat()})
    if cancel_fails:
        monkeypatch.setattr(studio_broker, "job_detail", AsyncMock(side_effect=HTTPException(502, "network")))
        await scheduler.advance_runs()
        assert (await st.require("run", row["id"]))["state"] == "running"
        monkeypatch.setattr(studio_broker, "job_detail", broker.job_detail)
    await scheduler.advance_runs()
    assert broker.cancelled == [1] and (await st.require("run", row["id"]))["state"] == "failed"


async def test_large_source_is_truncated_valid_json_and_used(broker, monkeypatch):
    row = await ready()
    policy = await st.policy("staff-prism")
    await st.put("policy", policy["id"], {**policy, "sources": ["queue"]})
    monkeypatch.setitem(sources.READERS, "queue", AsyncMock(return_value={"records": ['\\"текст' * 20000]}))
    monkeypatch.setattr(sources, "collect", COLLECT)
    data = await sources.collect(["queue"])
    assert data["truncated"] and len(json.dumps(data, ensure_ascii=False)) <= 30000
    await scheduler.advance_runs()
    await scheduler.advance_runs()
    assert (await st.require("run", row["id"]))["state"] == "done"
    assert "truncated" in broker.calls[0][1]


async def test_handoff_after_quota_uses_previous_successful_step(broker, monkeypatch):
    plan = await api.save_plan("handoff", engine.plans.Plan(
        rev=0, title="Передача", trigger="manual", enabled=False,
        steps=[engine.plans.Step(agent="staff-prism", prompt="Первый"),
               engine.plans.Step(agent="staff-atlas", prompt="Второй")]))
    row = await engine.enqueue(plan, str(uuid4()), "manual")
    for _ in range(3):
        await scheduler.advance_runs()
    detail = studio_broker.job_detail
    monkeypatch.setattr(studio_broker, "job_detail", AsyncMock(return_value={
        "status": "error", "error_code": "quota_exhausted"}))
    await scheduler.advance_runs()
    monkeypatch.setattr(studio_broker, "job_detail", detail)
    await release(await st.require("run", row["id"]))
    await scheduler.advance_runs()
    await scheduler.advance_runs()
    assert (await st.require("run", row["id"]))["state"] == "done"
    assert "RESULT-1" in broker.calls[-1][1] and "RESULT-2" not in broker.calls[-1][1]


async def test_real_source_adapter_failure_waits_and_retries(broker, monkeypatch):
    row = await ready()
    policy = await st.policy("staff-prism")
    await st.put("policy", policy["id"], {**policy, "sources": ["queue"]})
    reader = AsyncMock(side_effect=OSError("source offline"))
    monkeypatch.setitem(sources.READERS, "queue", reader)
    monkeypatch.setattr(sources, "collect", COLLECT)
    await scheduler.advance_runs()
    current = await st.require("run", row["id"])
    assert current["state"] == "queued" and current["due"] and not broker.calls
    reader.side_effect, reader.return_value = None, {"items": []}
    await release(current)
    await scheduler.advance_runs()
    await scheduler.advance_runs()
    assert (await st.require("run", row["id"]))["state"] == "done" and reader.await_count == 2
