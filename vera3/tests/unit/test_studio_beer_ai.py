"""Exercise the real Studio system messages up to the Broker transport on a test database."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from dashboard.console import studio_broker
from dashboard.console.department import api as department
from dashboard.console.department import decision
from dashboard.console.studio_team import engine, plans, scheduler
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from studio_kit import CATALOG, MODEL_ID, policy
from vera_shared.hub.connector_reads import Observation
from vera_shared.inbox.policy import BOTH, load_policy
from vera_shared.inbox.project_prompts import DEFAULT_PROJECT
from vera_shared.llm.agent_registry import get_agent
from vera_shared.office.agents import builder
from vera_shared.office.agents.draft import AgentDraft

pytestmark = pytest.mark.asyncio
EDITOR = "staff-beer-ai"
PLAN = "beer-ai-weekly"


@pytest_asyncio.fixture
async def transport(sqlite_db, monkeypatch):
    for key in (EDITOR, "staff-beer-ai-other"):
        draft = AgentDraft(key, key, MODEL_ID, "vera", persona="Editorial mission", active=True)
        await builder.save_agent_def(draft, expected_version=0, changed_by="test", catalog=CATALOG)
    await plans.save_policy(EDITOR, await policy(EDITOR, rules="Role restrictions"), await plans.roster())
    await st.put("inbox_project_rules", "vera", {"text": "Different project"})
    await st.put("inbox_agent_rules", EDITOR, {"text": "Editor restrictions"})
    model = AsyncMock(return_value={"id": MODEL_ID, "chat": "chat:fast"})
    post = AsyncMock(return_value={"job_id": 1})
    monkeypatch.setattr(studio_broker, "resolve_model", model)
    monkeypatch.setattr(studio_broker, "post_job", post)
    monkeypatch.setattr(engine, "read_context", AsyncMock(return_value=Observation()))
    return post


@pytest.mark.parametrize("prefetch", [True, False])
async def test_weekly_editor_system_messages(transport, prefetch):
    await st.put("inbox_project_rules", "beer-ai", {"text": "Edition brief"})
    if prefetch:
        await department.save_grants(EDITOR, department.Grants(
            rev=0, tools=["knowledge.list"], documents=[],
            prefetch=[decision.Action(tool="knowledge.list", args={})]))
    plan = await plans.save(PLAN, plans.Plan(
        rev=0, title="BEER AI", trigger="weekly", weekday=5, time="11:00", enabled=True,
        steps=[plans.Step(agent=EDITOR, prompt="Prepare the issue", review=False)]), await plans.roster())
    await st.put("plan", PLAN, {**plan, "next": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()})
    for _ in range(8):
        await scheduler.tick(schedule=True)
        if transport.await_count:
            break
    transport.assert_awaited_once()
    payload, ticket, _ = transport.await_args.args
    global_rules, instruction, task = payload["messages"]
    assert global_rules == {"role": "system", "content": (await get_agent("studio", runtime=True))["prompt"]}
    assert instruction["role"] == "system"
    for marker in ("Editorial mission", "Role restrictions", "Editor restrictions", "Edition brief", BOTH):
        assert marker in instruction["content"]
    assert "Different project" not in str(payload)
    assert task["role"] == "user" and task["content"].startswith("Prepare the issue")
    assert "Edition brief" not in task["content"]
    assert payload["no_shell"] and "tools" not in payload
    engine.read_context.assert_not_awaited()
    assert (await st.require("attempt", ticket))["rules"] == (await load_policy("beer-ai", EDITOR)).receipt
    if prefetch:
        context = json.loads(task["content"].split("\n", 1)[1])
        assert [tool["id"] for tool in context["tools"]] == ["knowledge.list"]
        assert not context["documents"] and not context["conversation"]


async def test_missing_editor_rules_keep_the_editor_scope(transport):
    await engine.send(await plans.current(EDITOR), "Prepare", "batch", "missing")
    payload = transport.await_args.args[0]
    assert DEFAULT_PROJECT in payload["messages"][1]["content"]
    assert "Different project" not in str(payload)
    assert (await st.require("attempt", "missing"))["rules"]["project"] == "beer-ai"
    engine.read_context.assert_not_awaited()


@pytest.mark.parametrize("project", [None, "office"])
async def test_other_profiles_keep_their_project_and_connectors(transport, project):
    await st.put("inbox_project_rules", "beer-ai", {"text": "Edition brief"})
    agent = await plans.current("staff-beer-ai-other")
    await engine.send({**agent, "project": project}, "BEER AI", "batch", "other")
    payload = transport.await_args.args[0]
    assert (await load_policy(project or "vera", agent["agent_def_id"])).prompt in payload["messages"][1]["content"]
    assert "Edition brief" not in str(payload)
    engine.read_context.assert_awaited_once()


async def test_project_edit_blocks_stale_submission(transport):
    async def update(model_id):
        await st.put("inbox_project_rules", "beer-ai", {"text": "Revised brief"})
        return {"id": model_id, "chat": "chat:fast"}

    studio_broker.resolve_model.side_effect = update
    with pytest.raises(HTTPException, match="Правила изменились"):
        await engine.send(await plans.current(EDITOR), "Prepare", "batch", "race")
    transport.assert_not_awaited()


@pytest.mark.parametrize("prefetch", [True, False])
async def test_editor_schedule_survives_downtime_policy_edit_and_temporary_refusal(transport, monkeypatch, prefetch):
    if prefetch:
        await department.save_grants(EDITOR, department.Grants(
            rev=0, tools=["knowledge.list"], documents=[],
            prefetch=[decision.Action(tool="knowledge.list", args={})]))
    plan = await plans.save(PLAN, plans.Plan(
        rev=0, title="BEER AI", trigger="weekly", weekday=5, time="11:00", enabled=True,
        steps=[plans.Step(agent=EDITOR, prompt="Prepare the issue")]), await plans.roster())
    await plans.save_policy(EDITOR, await policy(EDITOR, rules="Current editorial rules"), await plans.roster())
    resolve = studio_broker.resolve_model
    monkeypatch.setattr(studio_broker, "resolve_model", AsyncMock(side_effect=HTTPException(409, "Временный отказ")))
    old = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    await st.put("plan", PLAN, {**plan, "next": old})
    for _ in range(8):
        await scheduler.tick(schedule=True)
    [failed] = await st.rows("run")
    assert failed["state"] == "failed"
    current = await st.require("plan", PLAN)
    assert current["enabled"] and current["next"] > old and current["rev"] == plan["rev"]
    transport.assert_not_awaited()
    monkeypatch.setattr(studio_broker, "resolve_model", resolve)
    monkeypatch.setattr(studio_broker, "job_detail", AsyncMock(return_value={
        "status": "done", "text": json.dumps({"answer": "Готово"}), "agent": EDITOR}))
    await st.put("plan", PLAN, {**current, "next": st.clock()})
    for _ in range(8):
        await scheduler.tick(schedule=True)
    runs = await st.rows("run")
    assert sorted(row["state"] for row in runs) == ["done", "failed"]
    transport.assert_awaited_once()
    assert "Current editorial rules" in str(transport.await_args.args[0]["messages"])
    assert (await st.require("plan", PLAN))["rev"] == plan["rev"]


async def test_daily_plan_catches_latest_slot_once_and_retains_original_edition(transport, monkeypatch):
    monkeypatch.setenv("BEER_AI_DAILY_EDITION", "on")
    plan = await plans.save(PLAN, plans.Plan(
        rev=0, title="BEER AI", trigger="daily", time="11:00", tz="Asia/Ho_Chi_Minh", enabled=True,
        steps=[plans.Step(agent=EDITOR, prompt="Prepare the issue")]), await plans.roster())
    clock = ["2026-12-29T02:00:00+00:00"]  # 09:00 ICT, yesterday's 11:00 slot still open
    monkeypatch.setattr(st, "clock", lambda: clock[0])
    await st.put("plan", PLAN, {**plan, "next": "2026-12-26T04:00:00+00:00"})
    await scheduler.due()
    await scheduler.due()
    [first] = await st.rows("run")
    assert first["cadence"] == "daily" and first["scheduled_at"] == "2026-12-28T04:00:00+00:00"
    assert "Нет достойной новости" in first["steps"][0]["prompt"]
    assert (await st.require("plan", PLAN))["next"] == "2026-12-29T04:00:00+00:00"
    # A busy previous slot must not permanently discard today's due release.
    clock[0] = "2026-12-29T04:05:00+00:00"
    await scheduler.due()
    assert len(await st.rows("run")) == 1
    assert (await st.require("plan", PLAN))["next"] == "2026-12-29T04:00:00+00:00"
    await st.put("run", first["id"], {**first, "state": "done"})
    await scheduler.due()
    await scheduler.due()
    assert {r["scheduled_at"] for r in await st.rows("run")} == {
        "2026-12-28T04:00:00+00:00", "2026-12-29T04:00:00+00:00"}
    transport.assert_not_awaited()  # admission alone never calls a real/synthetic model


async def test_daily_switch_ignores_mismatched_weekly_plan(transport, monkeypatch):
    monkeypatch.setenv("BEER_AI_DAILY_EDITION", "on")
    plan = await plans.save(PLAN, plans.Plan(
        rev=0, title="BEER AI", trigger="weekly", weekday=5, time="11:00", enabled=True,
        steps=[plans.Step(agent=EDITOR, prompt="Prepare the issue")]), await plans.roster())
    await st.put("plan", PLAN, {**plan, "next": "2026-12-26T04:00:00+00:00"})
    await scheduler.due()
    assert await st.rows("run") == []
    transport.assert_not_awaited()


async def test_expired_daily_run_does_not_dispatch_after_downtime(transport, monkeypatch):
    monkeypatch.setenv("BEER_AI_DAILY_EDITION", "on")
    plan = await plans.save(PLAN, plans.Plan(
        rev=0, title="BEER AI", trigger="daily", time="11:00", enabled=True,
        steps=[plans.Step(agent=EDITOR, prompt="Prepare the issue")]), await plans.roster())
    clock = ["2026-12-29T04:05:00+00:00"]
    monkeypatch.setattr(st, "clock", lambda: clock[0])
    await st.put("plan", PLAN, {**plan, "next": "2026-12-29T04:00:00+00:00"})
    await scheduler.due()
    clock[0] = "2026-12-30T04:05:00+00:00"
    await scheduler.advance_runs()
    [expired] = await st.rows("run")
    assert expired["state"] == "failed"
    transport.assert_not_awaited()
    await scheduler.due()
    assert len(await st.rows("run")) == 2
