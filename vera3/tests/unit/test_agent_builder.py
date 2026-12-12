"""Конструктор агентов E9: исполнитель Офиса и персона SIM — одна схема, версии, задания."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from vera_shared.db import models_agents  # noqa: F401
from vera_shared.office.agents.builder import (
    AgentNotFound,
    AgentVersionConflict,
    add_assignment,
    agent_history,
    get_agent_view,
    list_agent_defs,
    load_for_run,
    save_agent_def,
)
from vera_shared.office.agents.draft import (
    AgentDraft,
    AssignmentDraft,
    InvalidDraft,
    agent_draft_from,
    assignment_draft_from,
    check_agent,
    check_schedule,
)

SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "docs" / "agent-def.schema.json")
                    .read_text(encoding="utf-8"))
VALIDATOR = Draft202012Validator(SCHEMA)
OUT = {"type": "object", "required": ["kind"], "properties": {"kind": {"type": "string"}}}

EXECUTOR = {"agent_def_id": "office-triage", "name": "Триаж Офиса", "model": "codex-sub",
            "app": "vera", "persona": None, "connectors": {"vera": {}}}
SIM_PERSONA = {"agent_def_id": "sim-marina", "name": "Марина", "model": "claude-sub",
               "app": "sim", "persona": "Ты Марина, 27 лет, пишешь коротко.",
               "connectors": {"sim/media": {"albums": ["private"]}, "vera/memory": {}}}


def _draft(body: dict) -> AgentDraft:
    return agent_draft_from(body["agent_def_id"], body)


def test_executor_and_sim_persona_are_one_schema():
    """Критерий E9: исполнитель Офиса и SIM-персона описаны одной схемой."""
    for body in (EXECUTOR, SIM_PERSONA):
        assert not list(VALIDATOR.iter_errors(body))
        check_agent(_draft(body))


@pytest.mark.parametrize("bad", [
    {**EXECUTOR, "app": "other"}, {**EXECUTOR, "agent_def_id": "Bad Id"},
    {**EXECUTOR, "connectors": {"nowhere": {}}},
    {**EXECUTOR, "connectors": {"vera": {"api_key": "x"}}},
    {**EXECUTOR, "connectors": {"sim/media": {"Auth_Header": "x"}}},
    {**EXECUTOR, "model": ""}, {**EXECUTOR, "name": " "},
])
def test_schema_and_checks_reject_the_same_drafts(bad):
    """Документ-схема для SIM и проверка Веры отвергают одно и то же."""
    assert list(VALIDATOR.iter_errors(bad))
    with pytest.raises(InvalidDraft):
        check_agent(_draft(bad))


@pytest.mark.parametrize("schedule", [None, "on:task_intake", "*/15 * * * *", "0 9 * * 1-5"])
def test_schedule_accepts_cron_or_event(schedule):
    assert check_schedule(schedule) == schedule


@pytest.mark.parametrize("schedule", ["every day", "* * *", "on:", "0 9 * * MON"])
def test_schedule_rejects_anything_else(schedule):
    with pytest.raises(InvalidDraft):
        check_schedule(schedule)


def test_request_bodies_with_wrong_types_are_refused():
    with pytest.raises(InvalidDraft):
        agent_draft_from("x1", {**EXECUTOR, "connectors": ["vera"]})
    with pytest.raises(InvalidDraft):
        assignment_draft_from("x1", {"deadline_s": "10"})


@pytest.mark.asyncio
async def test_versions_are_append_only_with_optimistic_lock(sqlite_db):
    first = await save_agent_def(_draft(SIM_PERSONA), expected_version=0, changed_by="owner")
    assert (first["version"], first["connectors"]) == (1, {
        "sim/media": {"albums": ["private"]}, "vera/memory": {}})
    with pytest.raises(AgentVersionConflict) as e:
        await save_agent_def(_draft(SIM_PERSONA), expected_version=0, changed_by="owner")
    assert e.value.current == 1
    second = await save_agent_def(_draft({**SIM_PERSONA, "model": "codex-sub",
                                          "connectors": {"sim/media": {}}}),
                                  expected_version=1, changed_by="owner")
    assert second["version"] == 2
    assert [h["model"] for h in await agent_history("sim-marina")] == ["codex-sub",
                                                                         "claude-sub"]
    old = await get_agent_view("sim-marina", 1)
    assert old["connectors"]["vera/memory"] == {}
    with pytest.raises(InvalidDraft):
        await save_agent_def(_draft(SIM_PERSONA), expected_version=2, changed_by=" ")


@pytest.mark.asyncio
async def test_list_filters_by_app_and_shows_latest(sqlite_db):
    await save_agent_def(_draft(EXECUTOR), expected_version=0, changed_by="owner")
    await save_agent_def(_draft(SIM_PERSONA), expected_version=0, changed_by="owner")
    await save_agent_def(_draft({**SIM_PERSONA, "name": "Марина 2"}), expected_version=1,
                         changed_by="owner")
    assert [a["agent_def_id"] for a in await list_agent_defs()] == ["office-triage",
                                                                    "sim-marina"]
    [sim] = await list_agent_defs("sim")
    assert (sim["name"], sim["version"]) == ("Марина 2", 2)


@pytest.mark.asyncio
async def test_assignment_runs_on_latest_active_version(sqlite_db):
    await save_agent_def(_draft(EXECUTOR), expected_version=0, changed_by="owner")
    job = await add_assignment(AssignmentDraft(
        assignment_id="classify", agent_def_id="office-triage", prompt="Вид задачи?",
        output_schema=OUT, priority="interactive", deadline_s=60, schedule="on:task_intake"))
    assert job["version"] == 1
    await save_agent_def(_draft({**EXECUTOR, "model": "claude-sub"}), expected_version=1,
                         changed_by="owner")
    agent, assignment = await load_for_run("classify")
    assert (agent.model, agent.version, agent.connectors) == ("claude-sub", 2, ("vera",))
    assert (assignment.priority, assignment.deadline_s) == ("interactive", 60)
    assert (await get_agent_view("office-triage"))["assignments"][0]["schedule"] == \
        "on:task_intake"
    await save_agent_def(_draft({**EXECUTOR, "active": False}), expected_version=2,
                         changed_by="owner")
    with pytest.raises(AgentNotFound):
        await load_for_run("classify")


@pytest.mark.asyncio
async def test_assignment_errors(sqlite_db):
    draft = AssignmentDraft(assignment_id="a1", agent_def_id="ghost", prompt="x",
                            output_schema=OUT)
    with pytest.raises(AgentNotFound):
        await add_assignment(draft)
    await save_agent_def(_draft(EXECUTOR), expected_version=0, changed_by="owner")
    ok = AssignmentDraft(assignment_id="a1", agent_def_id="office-triage", prompt="x",
                         output_schema=OUT)
    await add_assignment(ok)
    with pytest.raises(InvalidDraft):
        await add_assignment(ok)
    for bad in ({"type": "array"}, {"type": "object", "required": 5}):
        with pytest.raises(InvalidDraft):
            await add_assignment(AssignmentDraft(assignment_id="a2",
                                                 agent_def_id="office-triage", prompt="x",
                                                 output_schema=bad))
    with pytest.raises(AgentNotFound):
        await load_for_run("nope")
    with pytest.raises(AgentNotFound):
        await get_agent_view("ghost")
