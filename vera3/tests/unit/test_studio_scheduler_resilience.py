"""Schedules survive refusals, downtime and interrupted Broker submissions without owner edits."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from dashboard.console import studio_broker
from dashboard.console.studio_team import api, engine, plans, scheduler
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from studio_kit import FakeBroker, install_staff, patch_broker, policy
from test_department_sending import Broker, Crash
from vera_shared.hub.connector_reads import Observation

pytestmark = pytest.mark.asyncio
SUBMIT = studio_broker.submit


@pytest_asyncio.fixture
async def broker(sqlite_db, monkeypatch):
    await install_staff()
    fake = FakeBroker()
    patch_broker(monkeypatch, fake)
    monkeypatch.setattr(engine, "read_context", AsyncMock(return_value=Observation()))
    return fake


async def _plan() -> st.Row:
    return await api.save_plan("resilient", plans.Plan(
        rev=0, title="Проверка расписания", trigger="interval", interval_minutes=60, enabled=True,
        steps=[plans.Step(agent="staff-prism", prompt="Проверь данные")]))


async def _due(plan: st.Row) -> st.Row:
    slot = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    await st.put("plan", plan["id"], {**plan, "next": slot})
    await scheduler.due()
    return next(row for row in await st.rows("run") if row.get("scheduled_at") == slot)


@pytest.mark.parametrize("status", [409, 422])
async def test_refusal_keeps_schedule_and_next_slot_runs(broker, monkeypatch, status):
    plan = await _plan()
    first = await _due(plan)
    monkeypatch.setattr(studio_broker, "resolve_model", AsyncMock(side_effect=HTTPException(status, "Временный отказ")))
    await scheduler.advance_runs()
    assert (await st.require("run", first["id"]))["state"] == "failed"
    current = await st.require("plan", plan["id"])
    assert current["enabled"] and current["next"] > first["scheduled_at"] and current["rev"] == plan["rev"]
    monkeypatch.setattr(studio_broker, "resolve_model", broker.resolve_model)
    second = await _due(current)
    await scheduler.advance_runs()
    await scheduler.advance_runs()
    assert (await st.require("run", second["id"]))["state"] == "done" and len(broker.calls) == 1


async def test_review_does_not_block_next_slot_and_new_steps_are_automatic(broker):
    plan = await _plan()
    assert plan["steps"][0]["review"] is False
    old = await engine.enqueue(plan, str(uuid4()), "manual")
    await st.put("run", old["id"], {**old, "state": "review"})
    assert not await st.plan_busy(plan["id"])
    row = await _due(plan)
    await scheduler.advance_runs()
    await scheduler.advance_runs()
    assert (await st.require("run", row["id"]))["state"] == "done"
    assert (await st.require("run", old["id"]))["state"] == "review"


async def test_current_policy_applies_without_resaving_plan(broker):
    plan = await _plan()
    await api.policy("staff-prism", await policy("staff-prism", rules="Новые правила"))
    row = await _due(plan)
    await scheduler.advance_runs()
    assert (await st.require("run", row["id"]))["state"] == "running"
    assert "Новые правила" in broker.calls[0][0]["persona"]
    assert (await st.require("plan", plan["id"]))["rev"] == plan["rev"]


@pytest.mark.parametrize("interruption", [Crash, studio_broker.BrokerError])
async def test_restart_replays_exact_request_and_one_job(broker, monkeypatch, interruption):
    transport = Broker()
    monkeypatch.setattr(studio_broker, "request", transport.request)
    monkeypatch.setattr(studio_broker, "submit", SUBMIT)
    plan = await _plan()
    row = await _due(plan)
    transport.lost = True
    transport.fail = [Crash() if interruption is Crash else studio_broker.BrokerError(502, "Нет ответа")]
    if interruption is Crash:
        with pytest.raises(Crash):
            await scheduler.advance_runs()
    else:
        await scheduler.advance_runs()
    row = await st.require("run", row["id"])
    assert row["state"] == "sending" and len(transport.jobs) == 1
    await scheduler.advance_runs()
    assert len(transport.posts) == 1
    await api.policy("staff-prism", await policy("staff-prism", rules="Правка после перезапуска"))
    await st.put("run", row["id"], {**row, "due": None, "updated": (datetime.now(UTC) - timedelta(minutes=4)).isoformat()})
    await scheduler.advance_runs()
    recovered = await st.require("run", row["id"])
    assert recovered["state"] == "running" and recovered["jobs"] == [1]
    assert transport.posts[0] == transport.posts[1] and len(transport.jobs) == 1
    attempt = await st.require("attempt", row["submission"]["ticket"])
    assert attempt["status"] == "accepted" and attempt["job_id"] == 1
    assert (await st.require("plan", plan["id"]))["enabled"]


@pytest.mark.parametrize("failed", range(7))
async def test_tick_continues_after_each_independent_step_fails(monkeypatch, caplog, failed):
    calls = []

    def step(index):
        async def run(*args, **kwargs):
            calls.append(index)
            if index == failed:
                raise RuntimeError(f"Ошибка шага {index}")
        return run

    targets = [(scheduler, "nightly_tick"), (scheduler, "estimates_tick"), (scheduler, "due"), (scheduler, "advance_runs"),
               (scheduler.worker, "tick"), (scheduler.editor_media, "advance"), (scheduler.editor_alert, "check")]
    for index, (module, name) in enumerate(targets):
        monkeypatch.setattr(module, name, step(index))
    await scheduler.tick(schedule=True)
    assert calls == list(range(7)) and f"Ошибка шага {failed}" in caplog.text


async def test_default_handoff_runs_both_steps_without_approval(broker):
    plan = await api.save_plan("automatic", plans.Plan(
        rev=0, title="Автоматическая передача", trigger="manual", enabled=False,
        steps=[plans.Step(agent="staff-prism", prompt="Проверь данные"),
               plans.Step(agent="staff-atlas", prompt="Собери итог")]))
    row = await api.start(plan["id"], api.Launch(request_id=str(uuid4()), rev=plan["rev"]))
    for _ in range(4):
        await scheduler.advance_runs()
    final = await st.require("run", row["id"])
    assert final["state"] == "done" and final["jobs"] == [1, 2]
    assert all(event["state"] != "review" for event in final["events"])


@pytest.mark.parametrize("expired", [False, True])
async def test_saved_submission_waits_through_outage_but_never_replays_an_expired_key(broker, monkeypatch, expired):
    transport = Broker()
    monkeypatch.setattr(studio_broker, "request", transport.request)
    monkeypatch.setattr(studio_broker, "submit", SUBMIT)
    plan = await _plan()
    row = await _due(plan)
    transport.lost, transport.fail = True, [Crash()]
    with pytest.raises(Crash):
        await scheduler.advance_runs()
    row = await st.require("run", row["id"])
    if expired:
        row["submission"]["sent_at"] = (datetime.now(UTC) - timedelta(days=7)).isoformat()
    row["updated"] = (datetime.now(UTC) - timedelta(minutes=4)).isoformat()
    await st.put("run", row["id"], row)
    transport.lost, transport.fail = False, [studio_broker.BrokerError(502, "Сбой повтора")]
    await scheduler.advance_runs()
    current = await st.require("run", row["id"])
    if expired:
        assert current["state"] == "failed" and len(transport.posts) == 1
    else:
        assert current["state"] == "sending" and len(transport.posts) == 2
        await scheduler.advance_runs()
        assert len(transport.posts) == 2
        await st.put("run", row["id"], {**current, "due": None, "updated": row["updated"]})
        await scheduler.advance_runs()
        assert (await st.require("run", row["id"]))["jobs"] == [1]
        assert len(transport.posts) == 3 and len(transport.jobs) == 1
    assert (await st.require("plan", plan["id"]))["enabled"]
