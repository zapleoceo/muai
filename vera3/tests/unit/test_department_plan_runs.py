"""An hourly Studio plan of an agent with a prefetch list goes through the department engine."""
from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from dashboard.console import overview, routes, studio_broker
from dashboard.console.department import api as department
from dashboard.console.department import (
    decision,
    documents,
    economy,
    factories,
    plan_runs,
    store,
)
from dashboard.console.overview_contracts import Overview
from dashboard.console.sla import summarize
from dashboard.console.studio_team import api, engine, plans, scheduler
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from studio_kit import FakeBroker, install_staff, patch_broker

pytestmark = pytest.mark.asyncio
AGENT = "staff-pulse"
OTHER = "staff-iris"
READ = {"tool": "knowledge.read", "args": {"id": "notes"}}
LIST = {"tool": "knowledge.list", "args": {}}


@pytest_asyncio.fixture
async def broker(sqlite_db, monkeypatch):
    await install_staff()
    fake = FakeBroker()
    patch_broker(monkeypatch, fake)
    answers = {}

    async def result(job, *, cancel=False):
        if cancel:
            fake.cancelled.append(job)
            return {"state": "cancel_requested"}
        return {"agent": fake.calls[job - 1][0]["agent_def_id"], "status": fake.status.get(job, "done"),
                "text": json.dumps(answers.get(job, {"answer": f"Отчёт-{job}"}), ensure_ascii=False)}
    monkeypatch.setattr(studio_broker, "job_detail", result)
    await write("Очередь пуста")
    await department.save_grants(AGENT, department.Grants(
        rev=0, tools=["knowledge.read", "knowledge.list"], documents=["notes"],
        prefetch=[decision.Action(**READ)]))
    await hourly("control", AGENT)
    return fake, answers


async def write(text: str) -> None:
    old = await st.find("document", "notes")
    await documents.save("notes", documents.Edit(title="Заметки", text=text, rev=old["rev"] if old else 0))


async def hourly(key: str, agent: str) -> None:
    await plans.save(key, plans.Plan(
        rev=0, title="Ежечасный контроль", trigger="hourly", weekday=0, time="00:00", enabled=True,
        steps=[plans.Step(agent=agent, prompt="Отчёт по Офису", review=False)]), await plans.roster())


async def plant(key: str = "control", *, minutes: float = 1) -> str:
    """The planned hour has come `minutes` ago. Every call is another hour."""
    when = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
    await st.put("plan", key, {**await st.require("plan", key), "next": when})
    return when


async def drive(ticks: int = 8) -> st.Row:
    for _ in range(ticks):
        await scheduler.tick(schedule=True)
    return (await st.rows("run"))[0]


async def fire() -> st.Row:
    known = {r["id"] for r in await st.rows("run")}
    await plant()
    await drive()
    [run] = [r for r in await st.rows("run") if r["id"] not in known]
    return run


async def limit(value: int | None) -> None:
    await st.put("policy", AGENT, {**await st.policy(AGENT), "limit": value})


async def test_hour_runs_through_the_department_engine(broker):
    fake, _ = broker
    run = await fire()
    event = await store.require(run["department"])
    assert run["state"] == event["state"] == "done" and run["trigger"] == "schedule"
    assert event["source"] == "schedule" and event["economy"] and event["agent"] == AGENT
    assert [(a["tool"], a["prefetch"]) for a in event["actions"]] == [("knowledge.read", True)]
    assert len(fake.calls) == 1 and "Очередь пуста" in fake.calls[0][1]
    assert run["jobs"] == event["jobs"] == [1] and "answer" not in run
    assert (await api.run_detail(run["id"]))["answer"] == "Отчёт-1"
    assert [e["state"] for e in run["events"]][0] == "running"
    assert await st.used_today(AGENT) == 1


async def test_unchanged_hour_makes_no_call_and_changed_hour_sees_the_previous_report(broker):
    fake, _ = broker
    await fire()
    await limit(1)  # the only slot is used: an unchanged hour does not need one
    same = await fire()
    assert same["state"] == "done" and same["jobs"] == [] and len(fake.calls) == 1
    assert (await api.run_detail(same["id"]))["answer"] == economy.UNCHANGED
    assert "Без изменений" in same["events"][-1]["message"]
    await limit(None)
    await write("Две задачи ждут")
    changed = await fire()
    assert changed["state"] == "done" and len(fake.calls) == 2
    prompt = fake.calls[1][1]
    assert "Две задачи ждут" in prompt and "Отчёт-1" in prompt and economy.PREVIOUS in prompt
    assert economy.PREVIOUS not in fake.calls[0][1] and await st.used_today(AGENT) == 2


async def test_quiet_hour_with_only_the_windows_moved_makes_no_call(broker, monkeypatch):
    fake, _ = broker
    start = datetime(2026, 12, 20, 3, 30)
    old_day, old_week = start - timedelta(hours=23, minutes=40), start - timedelta(days=7) + timedelta(minutes=30)
    clock, fresh = {"now": start}, start - timedelta(hours=5)
    created, pairs = [old_day, fresh], [(old_week, old_week + timedelta(hours=1)), (fresh, fresh)]
    done = [("claude", old_week), ("claude", old_week), ("codex", fresh), (("codex", "gone"), old_week)]

    async def sla(days: int) -> object:
        now = clock["now"]
        return summarize([p for p in pairs if p[0] >= now - timedelta(days=days)], now, days)

    async def activity() -> list[st.Row]:
        return [hour.model_dump(mode="json") for hour in overview.flow(created, [], clock["now"])]

    async def view() -> Overview:
        now = clock["now"]
        people = overview.executors([], done, {"claude": now, "codex": now}, now)
        return Overview(generated_at=now, flow=[], executors=people, sla_days=[])
    monkeypatch.setattr(routes, "get_overview", view)
    for tool, run in (("office.sla", sla), ("office.activity", activity)):
        monkeypatch.setitem(factories._TOOLS, tool, dataclasses.replace(factories._TOOLS[tool], run=run))
    tools = ["office.queue", "office.sla", "office.activity", "office.executors"]
    await department.save_grants(AGENT, department.Grants(
        rev=1, tools=tools, documents=[], prefetch=[decision.Action(tool=tool) for tool in tools]))

    async def results(run: st.Row) -> dict[str, st.Row]:
        return {a["tool"]: a["result"] for a in (await store.require(run["department"]))["actions"]}
    first = await results(await fire())
    assert len(fake.calls) == 1
    clock["now"] = start + timedelta(hours=1)
    quiet = await fire()
    second = await results(quiet)
    assert all(first[tool] != second[tool] for tool in tools[1:])
    assert first["office.executors"]["hidden_offline"] == 1 and second["office.executors"]["hidden_offline"] == 0
    assert first["office.sla"]["total"] == 2 and second["office.sla"]["total"] == 1
    assert (await api.run_detail(quiet["id"]))["answer"] == economy.UNCHANGED and len(fake.calls) == 1
    clock["now"] = start + timedelta(hours=2)
    created.append(clock["now"] - timedelta(minutes=5))
    assert (await fire())["state"] == "done" and len(fake.calls) == 2


async def test_one_extra_round_at_most(broker):
    fake, answers = broker
    answers.update({1: {"actions": [LIST]}, 2: {"actions": [LIST]}})
    run = await fire()
    assert run["state"] == "failed" and run["events"][-1]["message"] == economy.EXHAUSTED
    assert len(fake.calls) == 2 and (await st.require("plan", "control"))["enabled"]


async def test_the_same_hour_never_runs_twice(broker):
    fake, _ = broker
    when = await plant()
    await scheduler.due()
    [run] = await st.rows("run")
    assert await asyncio.gather(*(plan_runs.start(run) for _ in range(3))) == [True] * 3
    # A restart that lost the shifted time fires the same hour again.
    await st.put("plan", "control", {**await st.require("plan", "control"), "next": when})
    await drive()
    await st.put("plan", "control", {**await st.require("plan", "control"), "next": when})
    await drive()
    assert len(await st.rows("run")) == len(await store.rows()) == len(fake.calls) == 1


async def test_used_up_limit_ends_the_run_and_keeps_the_plan_on(broker):
    fake, _ = broker
    await fire()
    await limit(1)
    await write("Две задачи ждут")
    run = await fire()
    plan = await st.require("plan", "control")
    assert run["state"] == "failed" and "Дневной лимит агента исчерпан" in run["events"][-1]["message"]
    assert plan["enabled"] and plan["next"] > st.clock() and len(fake.calls) == 1
    await limit(2)
    assert (await fire())["state"] == "done" and len(fake.calls) == 2


async def test_late_hour_is_skipped_without_a_call(broker):
    fake, _ = broker
    await plant(minutes=11)
    run = await drive()
    assert run["state"] == "failed" and "Пропущено" in run["events"][-1]["message"]
    assert not fake.calls and not await store.rows()
    assert (await st.require("plan", "control"))["enabled"]


async def test_other_agents_and_manual_runs_keep_the_studio_way(broker):
    fake, _ = broker
    await hourly("other", OTHER)
    await plant("other")
    run = await drive()
    assert run["plan"] == "other" and run["state"] == "done" and "department" not in run
    assert run["jobs"] == [1] and not await store.rows()
    assert "answer" not in await api.run_detail(run["id"])
    request = "00000000-0000-4000-8000-000000000001"
    await api.start("control", api.Launch(request_id=request, rev=1))
    await drive()
    manual = await api.run_detail(request)
    assert manual["state"] == "done" and "department" not in manual and len(fake.calls) == 2


async def test_studio_way_limit_keeps_the_plan_and_changed_rights_switch_it_off(broker):
    fake, _ = broker
    await hourly("other", OTHER)
    policy = await st.policy(OTHER)
    await st.put("policy", OTHER, {**policy, "limit": 1})
    await engine.send(await plans.current(OTHER), "Text", "batch", "ticket")
    await plant("other")
    run = await drive()
    assert run["state"] == "failed" and "лимит" in run["events"][-1]["message"] and len(fake.calls) == 1
    assert (await st.require("plan", "other"))["enabled"]
    for key, agent in (("other", OTHER), ("control", AGENT)):
        await st.put("policy", agent, {**await st.policy(agent), "rev": 9})
        await plant(key)
        await drive()
        assert not (await st.require("plan", key))["enabled"]
    assert len(fake.calls) == 1


async def test_owner_stops_the_run_before_and_after_the_send(broker):
    fake, _ = broker
    stop = api.Decision(index=0, action="stop")
    await plant()
    await scheduler.due()
    await scheduler.advance_runs()
    [run] = await st.rows("run")
    assert run["state"] == "running" and run["jobs"] == []
    await api.decision(run["id"], stop)
    await drive()
    assert (await store.require(run["department"]))["state"] == "cancelled" and not fake.calls
    fake.status[1] = "running"
    sent = await fire()
    assert sent["state"] == "running" and sent["jobs"] == [1]
    await api.decision(sent["id"], stop)
    with pytest.raises(HTTPException):
        await api.decision(sent["id"], stop)
    await drive()
    assert (await st.require("run", sent["id"]))["state"] == "cancelled" and fake.cancelled == [1]
    assert (await store.require(sent["department"]))["state"] == "cancelled" and len(fake.calls) == 1


async def test_paused_plan_sends_nothing(broker):
    fake, _ = broker
    await plant()
    await scheduler.due()
    await scheduler.advance_runs()
    await api.plan_action("control", "pause", api.Revision(rev=1))
    run = await drive()
    assert run["state"] == "failed" and "Процесс изменён" in run["events"][-1]["message"]
    assert not fake.calls


async def test_silent_job_expires_and_frees_the_next_hour(broker, monkeypatch):
    fake, _ = broker
    fake.status[1] = "running"
    assert (await fire())["state"] == "running"
    monkeypatch.setattr(plan_runs, "LIFETIME", timedelta(0))
    run = await drive(1)
    assert run["state"] == "failed" and run["events"][-1]["message"] == plan_runs.EXPIRED
    assert fake.cancelled == [1]
    monkeypatch.setattr(plan_runs, "LIFETIME", timedelta(hours=3))
    assert (await fire())["state"] == "done" and len(fake.calls) == 2
