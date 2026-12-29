"""Studio runs end to end on the test DB: approvals, limits, schedules and the races between them."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from dashboard.console import studio_broker
from dashboard.console.studio_team import api, engine, plans, scheduler
from dashboard.console.studio_team import state as st
from dashboard.console.studio_team.catalog import templates
from fastapi import HTTPException
from studio_kit import FakeBroker, edit_agent, install_staff, patch_broker, policy

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def broker(sqlite_db, monkeypatch):
    monkeypatch.delenv(scheduler.FLAG, raising=False)
    await install_staff()
    fake = FakeBroker()
    patch_broker(monkeypatch, fake)
    return fake


async def _morning_in_review(broker: FakeBroker) -> st.Row:
    req = api.Launch(request_id=str(uuid4()), rev=1)
    await api.start("morning", req)
    for _ in range(2):
        await scheduler.tick()
    run = await api.run_detail(req.request_id)
    assert run["state"] == "review" and run["jobs"] == [1]
    return run


async def test_templates_are_not_identified_by_name_or_id_alone(broker):
    data = await api.team()
    assert len(data["templates"]["agents"]) == 5
    assert data["templates"]["plans"] == ["health", "morning", "report"]
    agent = data["agents"][0]
    agent["policy"]["limit"] = 8

    def classified():
        return templates(data["agents"], data["plans"], set(), set())

    assert classified() == data["templates"]
    agent["persona"] += "!"
    assert agent["agent_def_id"] not in classified()["agents"]
    agent["persona"] = agent["persona"][:-1]
    agent["policy"]["rev"] += 1
    assert agent["agent_def_id"] not in classified()["agents"]
    plan = data["plans"][0]
    plan["title"] += "!"
    assert plan["id"] not in classified()["plans"]
    assert all(s["agent"] not in classified()["agents"] for s in plan["steps"])


async def test_launched_template_remains_visible_even_after_leaving_recent_history(broker, monkeypatch):
    await _morning_in_review(broker)
    monkeypatch.setattr(st, "RECENT_RUNS", 0)
    for row in await st.rows("run"):
        await st.put("run", row["id"], {**row, "state": "done"})
    await st.put("attempt", "previous", {"agent": "staff-prism", "at": "2001-01-01T00:00:00+00:00"})
    data = await api.team()
    assert not data["runs"]
    assert "morning" not in data["templates"]["plans"]
    assert {"staff-prism", "staff-iris", "staff-atlas"}.isdisjoint(data["templates"]["agents"])


async def test_pipeline(broker):
    data = await api.team()
    assert len(data["agents"]) == 5 and len(data["plans"]) == 3
    assert not any(p["enabled"] or p["next"] for p in data["plans"])
    assert data["scheduler_enabled"] is False
    assert all(a["policy"]["limit"] is None for a in data["agents"])
    run = await _morning_in_review(broker)
    yes = api.Decision(index=0, action="continue")
    await api.decision(run["id"], yes)
    with pytest.raises(HTTPException):
        await api.decision(run["id"], yes)
    await scheduler.tick()
    await scheduler.tick()
    assert len(broker.calls) == 2 and "RESULT-1" in broker.calls[1][1] and "counts" in broker.calls[1][1]
    assert (await api.run_detail(run["id"]))["state"] == "done"
    assert len((await api.team())["attempts"]) == 2


async def test_each_step_uses_the_agent_version_current_when_it_is_sent(broker):
    first, second = [s["agent"] for s in (await st.require("plan", "morning"))["steps"]]
    version = await edit_agent(first, "Первая правка")
    run = await _morning_in_review(broker)
    await edit_agent(second, "Вторая правка")
    await api.decision(run["id"], api.Decision(index=0, action="continue"))
    for _ in range(2):
        await scheduler.tick()
    assert (await api.run_detail(run["id"]))["state"] == "done"
    assert "Первая правка" in broker.calls[0][0]["persona"] and "Вторая правка" in broker.calls[1][0]["persona"]
    assert [a["version"] for a in await st.rows("attempt") if a["agent"] == first] == [version]


async def test_handoff_text_is_capped(broker, monkeypatch):
    async def long_detail(job_id, *, cancel=False):
        return {"agent": "staff-atlas", "status": "done", "text": "x" * 30_000}

    monkeypatch.setattr(studio_broker, "job_detail", long_detail)
    agent = await plans.current("staff-iris")
    await engine.send(agent, "Сравни", "batch", str(uuid4()), previous=7)
    assert "x" * 24_000 in broker.calls[0][1] and "x" * 24_001 not in broker.calls[0][1]


async def test_invalid_grants_and_stale_plan(broker):
    k = "staff-atlas"
    for fields in [{"lead": "staff-pixel"}, {"sources": ["unknown"]}, {"peers": [k]}]:
        with pytest.raises(HTTPException):
            await api.policy(k, await policy(k, **fields))
    launch = api.Launch(request_id=str(uuid4()), rev=1)
    await api.start("morning", launch)
    await api.policy(k, await policy(k, limit=4))
    await scheduler.tick()
    assert (await api.run_detail(launch.request_id))["state"] == "failed"
    with pytest.raises(HTTPException):
        await api.start("morning", api.Launch(request_id=str(uuid4()), rev=1))
    await api.policy("staff-iris", await policy("staff-iris", peers=[]))
    with pytest.raises(HTTPException, match="не может передать"):
        await plans.validate(await st.require("plan", "morning"), await plans.roster(), pin=True)
    assert not broker.calls


async def test_daily_cap_is_off_by_default_and_applies_when_set(broker):
    k = "staff-prism"
    agent = await plans.current(k)
    for _ in range(9):
        await engine.send(agent, "Text", "batch", str(uuid4()))
    assert len(broker.calls) == 9 and await st.used_today(k) == 9
    await api.policy(k, await policy(k, limit=1))
    agent = await plans.current("staff-iris")
    await api.policy("staff-iris", await policy("staff-iris", limit=1))
    ticket = str(uuid4())
    for _ in range(2):
        assert (await engine.send(agent, "Text", "batch", ticket))["job_id"] == 10
    with pytest.raises(HTTPException, match="лимит"):
        await engine.send(agent, "Text", "batch", str(uuid4()))
    assert len(broker.calls) == 10


async def test_parallel_sends_reserve_one_slot(broker):
    await api.policy("staff-prism", await policy("staff-prism", limit=1))
    agent = await plans.current("staff-prism")
    results = await asyncio.gather(*(engine.send(agent, "Text", "batch", str(uuid4()))
                                     for _ in range(3)), return_exceptions=True)
    assert sum(isinstance(r, HTTPException) for r in results) == 2 and len(broker.calls) == 1


async def test_approve_and_stop_cannot_both_win(broker):
    run = await _morning_in_review(broker)
    results = await asyncio.gather(
        api.decision(run["id"], api.Decision(index=0, action="continue")),
        api.decision(run["id"], api.Decision(index=0, action="stop")), return_exceptions=True)
    assert sum(isinstance(r, HTTPException) and r.status_code == 409 for r in results) == 1
    final = await api.run_detail(run["id"])
    assert (final["state"], final["index"]) in (("queued", 1), ("cancelled", 0))


async def test_stop_while_job_completes_stays_cancelled(broker):
    await _morning_in_review(broker)
    req = api.Launch(request_id=str(uuid4()), rev=1)
    await api.start("health", req)
    await scheduler.tick()
    run = await api.run_detail(req.request_id)
    assert run["state"] == "running"
    broker.hold_detail = asyncio.Event()
    polling = asyncio.create_task(scheduler.tick())
    await broker.waiting.wait()
    await api.decision(run["id"], api.Decision(index=0, action="stop"))
    broker.hold_detail.set()
    await polling
    broker.hold_detail = None
    await scheduler.tick()
    final = await api.run_detail(run["id"])
    assert final["state"] == "cancelled" and len(broker.calls) == 2
    assert broker.cancelled == [2]


async def test_handoff_revoked_during_model_fetch_sends_nothing(broker):
    req = await _morning_in_review(broker)
    await api.decision(req["id"], api.Decision(index=0, action="continue"))
    broker.hold_model = asyncio.Event()
    dispatching = asyncio.create_task(scheduler.tick())
    await broker.waiting.wait()
    await api.policy("staff-iris", await policy("staff-iris", peers=[]))
    broker.hold_model.set()
    await dispatching
    run = await api.run_detail(req["id"])
    assert run["state"] == "failed" and len(broker.calls) == 1
    attempts = (await api.team())["attempts"]
    assert [a["status"] for a in attempts if a["index"] == 1] == ["error"]


async def test_two_models_and_quota_fallback(broker, monkeypatch):
    plan = await st.require("plan", "report")
    first, second = "codex-sub/test", "claude-sub/test"
    form = plans.Plan(
        rev=plan["rev"], title="Обзор", trigger="interval", interval_minutes=360,
        enabled=True, steps=[plans.Step(agent=plan["steps"][0]["agent"],
                                        prompt="Проверь данные проекта", models=[first, second])],
    )
    saved = await api.save_plan("report", form)
    attempted = []

    async def submit(agent, *args, **kwargs):
        attempted.append(agent["model"])
        if len(attempted) == 3:
            raise studio_broker.BrokerError(429, "quota", status=429)
        return await broker.submit(agent, *args, **kwargs)

    monkeypatch.setattr(studio_broker, "submit", submit)
    for _ in range(3):
        run = await api.start("report", api.Launch(request_id=str(uuid4()), rev=saved["rev"]))
        await scheduler.advance_runs()
        await scheduler.advance_runs()
        assert (await api.run_detail(run["id"]))["state"] == "done"
    assert attempted == [first, second, first, second]
    assert len(broker.calls) == 3


@pytest.mark.parametrize("state", ["queued", "sending", "running", "review"])
async def test_schedule_waits_for_previous_revision(broker, state):
    plan = await st.require("plan", "report")
    old = await engine.enqueue(plan, str(uuid4()), "schedule")
    await st.put("run", old["id"], {**old, "state": state})
    plan.update(enabled=True, trigger="interval", interval_minutes=360,
                rev=plan["rev"] + 1, next=st.clock())
    plan["steps"][0]["prompt"] = "Новая редакция поручения"
    await st.put("plan", "report", plan)
    with pytest.raises(HTTPException) as conflict:
        await api.start("report", api.Launch(request_id=str(uuid4()), rev=2))
    assert conflict.value.status_code == 409

    await scheduler.due()
    assert [r["id"] for r in await st.rows("run")] == [old["id"]]
    skipped = await st.require("plan", "report")
    assert skipped["next"] > skipped["last_skip"]

    await st.put("run", old["id"], {**old, "state": "done"})
    await st.put("plan", "report", {**skipped, "next": st.clock()})
    await asyncio.gather(scheduler.due(), scheduler.due())
    assert sorted(r["revision"] for r in await st.rows("run")) == [1, 2]


@pytest.mark.parametrize(("timing", "expected"), [
    ({"trigger": "workdays", "time": "09:00"}, "2026-12-14T02:00:00+00:00"),
    ({"trigger": "interval", "interval_minutes": 1}, "2026-12-11T12:01:00+00:00"),
])
async def test_schedule_and_stop(broker, monkeypatch, timing, expected):
    plan = await st.require("plan", "report")
    now = datetime(2026, 12, 11, 12, 0, 20, tzinfo=UTC)
    plan.update(enabled=True, **timing)
    assert plans.next_time(plan, now) == expected
    plan["next"] = st.clock()
    await st.put("plan", "report", plan)
    await scheduler.tick()
    assert await st.rows("run") == []
    monkeypatch.setenv(scheduler.FLAG, "1")
    await scheduler.due()
    await scheduler.due()
    runs = await st.rows("run")
    assert len(runs) == 1 and runs[0]["trigger"] == "schedule"
    assert (await api.team())["scheduler_enabled"] is True
    await api.decision(runs[0]["id"], api.Decision(index=0, action="stop"))
    await api.plan_action("report", "pause", api.Revision(rev=1))
    await scheduler.tick()
    assert not (await st.require("plan", "report"))["enabled"] and not broker.calls
    await st.put("plan", "report", {**plan, "next": (datetime.now(UTC) - timedelta(days=1)).isoformat()})
    await scheduler.tick()
    assert sorted(r["state"] for r in await st.rows("run")) == ["cancelled", "failed"]
    assert not broker.calls


@pytest.mark.parametrize(("now", "expected"), [
    ("2026-03-28T23:00:00+00:00", "2026-03-30T00:30:00+00:00"),
    ("2026-10-25T00:30:00+00:00", "2026-10-26T01:30:00+00:00"),
])
async def test_cron_skips_missing_time_and_does_not_repeat_ambiguous_time(now, expected):
    plan = {"enabled": True, "trigger": "cron", "cron": "30 2 * * *", "tz": "Europe/Berlin"}
    assert plans.next_time(plan, datetime.fromisoformat(now)) == expected


async def test_flag_off_never_triggers_but_manual_runs_progress(broker):
    plan = await st.require("plan", "report")
    await st.put("plan", "report", {**plan, "enabled": True, "next": st.clock()})
    req = api.Launch(request_id=str(uuid4()), rev=1)
    await api.start("health", req)
    for _ in range(3):
        await scheduler.tick()
    runs = await st.rows("run")
    assert [r["plan"] for r in runs] == ["health"] and len(broker.calls) == 1
    assert runs[0]["state"] == "done"


async def test_worker_always_starts_schedules_follow_the_flag(monkeypatch):
    monkeypatch.delenv(scheduler.FLAG, raising=False)
    monkeypatch.setattr(scheduler, "INTERVAL_S", 3600)
    ticks = []

    async def tick(*, schedule=None):
        ticks.append(scheduler.schedule_enabled())

    monkeypatch.setattr(scheduler, "tick", tick)
    task = asyncio.create_task(scheduler.loop())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and ticks == [False]
    monkeypatch.setenv(scheduler.FLAG, "1")
    assert scheduler.schedule_enabled()
