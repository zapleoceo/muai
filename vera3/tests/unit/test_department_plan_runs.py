"""An hourly Studio plan of an agent with a prefetch list goes through the department engine."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from dashboard.console import overview, routes, studio_broker
from dashboard.console.contracts import SlaView
from dashboard.console.department import api as department
from dashboard.console.department import (
    decision,
    documents,
    economy,
    listener_repo,
    plan_runs,
    routing,
    store,
    worker,
)
from dashboard.console.department.adapters import TASK_PREFIX
from dashboard.console.overview_contracts import Overview
from dashboard.console.sla import summarize
from dashboard.console.studio_team import api, engine, plans, scheduler, sources
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from studio_kit import FakeBroker, edit_agent, install_staff, patch_broker
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorEventRow
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.room import tasks
from vera_shared.room.task_metadata import correct_metadata
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
AGENT = "staff-atlas"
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


async def test_scheduled_plan_uses_the_current_agent_version(broker):
    """The agent was edited after the plan was saved, as with the BEER AI edition of 2027-01-02."""
    fake, _ = broker
    await edit_agent(AGENT, "Новая инструкция")
    run = await fire()
    assert run["state"] == "done", run["events"]
    assert "Новая инструкция" in fake.calls[0][0]["persona"]
    assert (await st.require("plan", "control"))["enabled"]


async def test_scheduled_rotation_recovers_after_terminal_quota(broker, monkeypatch):
    fake, _ = broker
    plan = await st.require("plan", "control")
    models = ["codex-sub/test", "claude-sub/test"]
    plan["steps"][0].update(models=models, read_only=True)
    await st.put("plan", "control", plan)
    await department.save_grants(AGENT, department.Grants(
        rev=1, tools=["knowledge.read", "knowledge.save"], documents=["notes"],
        prefetch=[decision.Action(**READ)],
    ))
    detail = studio_broker.job_detail

    async def quota(job, **kwargs):
        if job == 1:
            return {"status": "error", "error_code": "quota_exhausted"}
        return await detail(job, **kwargs)

    monkeypatch.setattr(studio_broker, "job_detail", quota)
    run = await fire()
    assert run["state"] == "done"
    event = await store.require(run["department"])
    assert (await decision.permissions(event))["tools"] == ["knowledge.read"]
    assert all(agent["no_shell"] for agent, _ in fake.calls)
    assert [agent["model"] for agent, _ in fake.calls] == models
    await write("Новые данные")
    assert (await fire())["state"] == "done"
    assert [agent["model"] for agent, _ in fake.calls] == [*models, models[1]]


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


def _event(kind: str, *, ago: timedelta = timedelta(0), **values: object) -> RoomTaskEventRow:
    return RoomTaskEventRow(**{"room": "main", "task_id": "T-1", "kind": kind, "agent": "claude",
                               "at": utc_naive_now() - ago, **values})


async def journal(*rows: object) -> None:
    async with get_session() as s:
        s.add_all(rows)


async def office(tools: list[str]) -> None:
    await department.save_grants(AGENT, department.Grants(
        rev=1, tools=tools, documents=[], prefetch=[decision.Action(tool=tool) for tool in tools]))


@pytest.fixture
def windows(monkeypatch) -> dict[str, datetime]:
    """Real window arithmetic over fixed facts. Moving `now` only drops old facts."""
    start = datetime(2026, 12, 20, 3, 30)
    clock = {"now": start}
    old_day, old_week, fresh = (start - timedelta(hours=23, minutes=40),
                                start - timedelta(days=7) + timedelta(minutes=30), start - timedelta(hours=5))
    pairs = [(old_week, old_week + timedelta(hours=1)), (fresh, fresh)]
    done = [("claude", old_week), ("claude", old_week), ("codex", fresh), (("codex", "gone"), old_week)]

    async def sla(days: int) -> SlaView:
        now = clock["now"]
        return summarize([p for p in pairs if p[0] >= now - timedelta(days=days)], now, days)

    async def activity() -> list[st.Row]:
        return [hour.model_dump(mode="json") for hour in overview.flow([old_day, fresh], [], clock["now"])]

    async def view() -> Overview:
        now = clock["now"]
        people = overview.executors([], done, {"claude": now, "codex": now}, now)
        return Overview(generated_at=now, flow=[], executors=people, sla_days=[])
    monkeypatch.setattr(routes, "get_overview", view)
    monkeypatch.setattr(routes, "get_sla", sla)
    monkeypatch.setattr(sources, "activity", activity)
    return clock


async def test_moved_windows_and_service_noise_make_no_call(broker, windows):
    fake, _ = broker
    tools = ["office.queue", "office.sla", "office.activity", "office.executors"]
    await tasks.claim(room="main", task_id="T-1", agent="claude", lease_seconds=900, title="Задача")
    await office(tools)

    async def results(run: st.Row) -> dict[str, st.Row]:
        return {a["tool"]: a["result"] for a in (await store.require(run["department"]))["actions"]}
    first = await results(await fire())
    assert len(fake.calls) == 1
    # An hour, a day of silence, more than a week: old facts leave the windows one after another.
    for passed in (timedelta(hours=1), timedelta(hours=30), timedelta(days=9)):
        windows["now"] = datetime(2026, 12, 20, 3, 30) + passed
        quiet = await fire()
        moved = await results(quiet)
        assert all(first[tool] != moved[tool] for tool in tools[1:])
        assert (await api.run_detail(quiet["id"]))["answer"] == economy.UNCHANGED
    assert moved["office.sla"]["total"] == 0 and moved["office.executors"]["hidden_offline"] == 0
    await journal(_event("heartbeat", data={"via": "lease"}), _event("heartbeat"),
                  _event("watchdog_action", agent="watchdog", data={"action": "remind"}),
                  _event("offer_sent"), _event("offer_expired"), _event("progress", source_kind="test"),
                  _event("created", task_id=TASK_PREFIX + "1"),
                  OfficeExecutorEventRow(executor_id="x", kind="room_report", data={"epoch": 1}))
    assert (await api.run_detail((await fire())["id"]))["answer"] == economy.UNCHANGED
    assert len(fake.calls) == 1


async def test_late_and_corrected_records_make_one_call_each(broker, windows):
    fake, _ = broker
    await office(["office.sla", "office.activity"])  # without the queue: only the journal can tell
    held = await tasks.claim(room="main", task_id="T-1", agent="claude", lease_seconds=900, title="Задача")
    card = await tasks.release(room="main", task_id="T-1", agent="claude", status="open",
                               fencing_token=held["fencing_token"])
    await fire()
    await journal(_event("done", task_id="T-late", ago=timedelta(hours=9)))
    await fire()
    assert len(fake.calls) == 2
    await correct_metadata(room="main", task_id="T-1", agent="dot", expected_updated_at=card["updated_at"],
                           reason="Исправлен ответственный", responsible="codex")
    await fire()
    assert len(fake.calls) == 3
    await fire()
    assert len(fake.calls) == 3


@pytest.mark.parametrize(("kind", "data", "counts"), [
    *((kind, None, True) for kind in (
        "created", "claimed", "offer_accepted", "handoff_accept", "progress", "blocked", "unblocked", "question",
        "answered", "metadata_updated", "lease_expired", "released", "done", "cancelled", "qa_passed")),
    ("heartbeat", {"metadata_changed": True}, True), ("watchdog_action", {"action": "owner_snooze"}, True),
    ("heartbeat", None, False), ("watchdog_action", None, False), ("offer_declined", None, False),
    ("offer_withdrawn", None, False)])
async def test_journal_revision_counts_facts_only(sqlite_db, kind, data, counts):
    async def revision() -> str:
        async with get_session() as s:
            return await listener_repo.office_revision(s)
    before = await revision()
    await journal(_event(kind, data=data, ago=timedelta(days=30)))
    assert (await revision() != before) is counts


async def test_multiple_extra_rounds_complete(broker):
    fake, answers = broker
    answers.update({1: {"actions": [LIST]}, 2: {"actions": [LIST]}})
    run = await fire()
    assert run["state"] == "done"
    assert len(fake.calls) == 3 and (await st.require("plan", "control"))["enabled"]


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


async def test_event_keeps_the_planned_time_of_a_late_start(broker):
    when = await plant(minutes=9)
    await scheduler.tick(schedule=True)
    [event] = await store.rows()
    assert worker.planned(event) == datetime.fromisoformat(when)


async def test_legacy_daily_limit_does_not_stop_a_scheduled_run(broker):
    fake, _ = broker
    await fire()
    await limit(1)
    await write("Две задачи ждут")
    run = await fire()
    plan = await st.require("plan", "control")
    assert run["state"] == "done"
    assert plan["enabled"] and plan["next"] > st.clock() and len(fake.calls) == 2
    await limit(2)
    assert (await fire())["state"] == "done" and len(fake.calls) == 2


async def test_late_hour_runs_after_downtime(broker):
    fake, _ = broker
    await plant(minutes=11)
    run = await drive()
    assert run["state"] == "done" and len(fake.calls) == 1
    assert len(await store.rows()) == 1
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


async def test_studio_way_limit_and_policy_changes_keep_the_plan_enabled(broker):
    fake, _ = broker
    await hourly("other", OTHER)
    policy = await st.policy(OTHER)
    await st.put("policy", OTHER, {**policy, "limit": 1})
    await engine.send(await plans.current(OTHER), "Text", "batch", "ticket")
    await plant("other")
    run = await drive()
    assert run["state"] == "done" and len(fake.calls) == 2
    assert (await st.require("plan", "other"))["enabled"]
    for key, agent in (("other", OTHER), ("control", AGENT)):
        await st.put("policy", agent, {**await st.policy(agent), "rev": 9, "limit": None})
        await plant(key)
        await drive()
        assert (await st.require("plan", key))["enabled"]
    assert len(fake.calls) == 4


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


async def test_quota_wait_does_not_expire_the_department_plan(broker, monkeypatch):
    fake, _ = broker
    await plant()
    await scheduler.due()
    await scheduler.advance_runs()
    [run] = await st.rows("run")
    event = await store.require(run["department"])
    await routing.record(event, "queued", "agent", "Ждёт лимита подписки", waits="Ждёт лимита подписки")
    monkeypatch.setattr(plan_runs, "LIFETIME", timedelta(0))
    await plan_runs.follow(await st.require("run", run["id"]))
    assert (await st.require("run", run["id"]))["state"] == "running"
    assert fake.cancelled == []


async def test_quota_wait_does_not_hide_timeout_of_resumed_job(broker):
    fake, _ = broker
    fake.status[1] = "running"
    run = await fire()
    event = await store.require(run["department"])
    old = (datetime.now(UTC) - timedelta(hours=4)).isoformat()
    event = await store.save({**event, "created": old, "waits": "Ждёт лимита подписки"})
    await plan_runs.follow(run)
    assert (await st.require("run", run["id"]))["state"] == "running" and not fake.cancelled
    await store.save({**event, "at": old})
    await plan_runs.follow(await st.require("run", run["id"]))
    assert (await st.require("run", run["id"]))["state"] == "failed" and fake.cancelled == [1]
