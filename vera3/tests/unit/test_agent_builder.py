"""Конструктор агентов E9: одна строгая схема, каталог перед включением, точная версия запуска."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from vera_shared.db import models_agents  # noqa: F401
from vera_shared.office.agents.activation import check_activation, current_catalog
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
    AssignmentDraft,
    InvalidDraft,
    agent_draft_from,
    assignment_draft_from,
    check_schedule,
)
from vera_shared.office.ports.model_gateway import ModelInfo

SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "docs" / "agent-def.schema.json")
                    .read_text(encoding="utf-8"))
VALIDATOR = Draft202012Validator(SCHEMA)
OUT = {"type": "object", "required": ["kind"], "properties": {"kind": {"type": "string"}}}
CATALOG = (ModelInfo("codex-sub", True, ("interactive", "batch")),
           ModelInfo("claude-sub", True, ("batch",)), ModelInfo("paid-x", False, ("batch",)))

EXECUTOR = {"agent_def_id": "office-triage", "name": "Триаж Офиса", "model": "codex-sub",
            "app": "vera", "persona": None, "connectors": [{"grant": "vera"}]}
SIM_PERSONA = {"agent_def_id": "sim-marina", "name": "Марина", "model": "claude-sub",
               "app": "sim", "persona": "Ты Марина, 27 лет, пишешь коротко.",
               "connectors": [{"grant": "sim/media", "tools": ["list_albums"]},
                              {"grant": "vera/memory"}]}


def _draft(body: dict, **over):
    full = {**body, **over}
    return agent_draft_from(full["agent_def_id"], {k: v for k, v in full.items()
                                                   if k != "agent_def_id"})


def test_executor_and_sim_persona_are_one_schema():
    """Критерий E9: исполнитель Офиса и SIM-персона описаны одной схемой."""
    for body in (EXECUTOR, SIM_PERSONA):
        assert not list(VALIDATOR.iter_errors(body))
        assert _draft(body).active is False


@pytest.mark.parametrize("bad", [
    {**EXECUTOR, "app": "other"}, {**EXECUTOR, "agent_def_id": "Bad Id"},
    {**EXECUTOR, "connectors": [{"grant": "nowhere"}]},
    {**EXECUTOR, "connectors": [{"grant": "Vera"}]},
    {**EXECUTOR, "connectors": [{"grant": "vera/"}]},
    {**EXECUTOR, "connectors": [{"grant": "vera", "api_key": "x"}]},
    {**EXECUTOR, "connectors": [{"grant": "vera", "tools": [{"deep": 1}]}]},
    {**EXECUTOR, "connectors": {"vera": {}}},
    {**EXECUTOR, "model": ""}, {**EXECUTOR, "name": " "},
    {**EXECUTOR, "active": "yes"}, {**EXECUTOR, "active": 1},
    {**EXECUTOR, "surprise": True},
])
def test_schema_and_server_reject_the_same_drafts(bad):
    """Dot #8691: строгий вход, сервер и публичная схема совпадают."""
    assert list(VALIDATOR.iter_errors(bad))
    with pytest.raises(InvalidDraft):
        _draft(bad)


def test_duplicate_grants_are_refused():
    with pytest.raises(InvalidDraft):
        _draft(EXECUTOR, connectors=[{"grant": "vera"}, {"grant": "vera"}])


@pytest.mark.parametrize("schedule", [None, "on:task_intake", "*/15 * * * *", "0 9 * * 1-5"])
def test_schedule_accepts_cron_or_event(schedule):
    assert check_schedule(schedule) == schedule


@pytest.mark.parametrize("schedule", ["every day", "* * *", "on:", "0 9 * * MON", 5])
def test_schedule_rejects_anything_else(schedule):
    with pytest.raises(InvalidDraft):
        check_schedule(schedule)


@pytest.mark.parametrize("body", [{"deadline_s": "10"}, {"extra": 1}, {"priority": "now"},
                                  {"assignment_id": "a1", "prompt": "x", "output_schema": OUT,
                                   "deadline_s": True}])
def test_assignment_bodies_are_strict(body):
    with pytest.raises(InvalidDraft):
        assignment_draft_from("x1", body)


@pytest.mark.parametrize(("model", "lanes", "catalog"), [
    ("codex-sub", (), None), ("ghost", (), CATALOG), ("paid-x", (), CATALOG),
    ("claude-sub", ("interactive",), CATALOG)])
def test_activation_needs_a_subscription_model_with_the_lane(model, lanes, catalog):
    with pytest.raises(InvalidDraft):
        check_activation(model, lanes, catalog)


@pytest.mark.asyncio
async def test_no_catalog_yet_means_agents_save_inactive_only(sqlite_db):
    assert await current_catalog() is None
    with pytest.raises(InvalidDraft, match="catalog"):
        await save_agent_def(_draft(EXECUTOR, active=True), expected_version=0,
                             changed_by="owner", catalog=None)
    saved = await save_agent_def(_draft(EXECUTOR), expected_version=0, changed_by="owner",
                                 catalog=None)
    assert (saved["version"], saved["active"]) == (1, False)


@pytest.mark.asyncio
async def test_versions_are_append_only_with_optimistic_lock(sqlite_db):
    first = await save_agent_def(_draft(SIM_PERSONA), expected_version=0, changed_by="owner",
                                 catalog=CATALOG)
    assert first["connectors"] == [{"grant": "sim/media", "tools": ["list_albums"]},
                                   {"grant": "vera/memory", "tools": []}]
    with pytest.raises(AgentVersionConflict) as e:
        await save_agent_def(_draft(SIM_PERSONA), expected_version=0, changed_by="owner",
                             catalog=CATALOG)
    assert e.value.current == 1
    await save_agent_def(_draft(SIM_PERSONA, model="codex-sub", connectors=[]),
                         expected_version=1, changed_by="owner", catalog=CATALOG)
    assert [h["model"] for h in await agent_history("sim-marina")] == ["codex-sub",
                                                                         "claude-sub"]
    assert (await get_agent_view("sim-marina", 1))["connectors"][1]["grant"] == "vera/memory"
    with pytest.raises(InvalidDraft):
        await save_agent_def(_draft(SIM_PERSONA), expected_version=2, changed_by=" ",
                             catalog=CATALOG)


@pytest.mark.asyncio
async def test_list_filters_by_app_and_shows_latest(sqlite_db):
    for body, version in ((EXECUTOR, 0), (SIM_PERSONA, 0), ({**SIM_PERSONA, "name": "М2"}, 1)):
        await save_agent_def(_draft(body), expected_version=version, changed_by="owner",
                             catalog=None)
    assert [a["agent_def_id"] for a in await list_agent_defs()] == ["office-triage",
                                                                    "sim-marina"]
    [sim] = await list_agent_defs("sim")
    assert (sim["name"], sim["version"]) == ("М2", 2)


@pytest.mark.asyncio
async def test_run_loads_the_exact_version_in_its_own_app_without_connectors(sqlite_db):
    """Dot #8688: точная версия, авторизованный контекст (app), коннекторы пока выключены."""
    await save_agent_def(_draft(EXECUTOR, active=True), expected_version=0, changed_by="owner",
                         catalog=CATALOG)
    job = await add_assignment(AssignmentDraft(
        assignment_id="classify", agent_def_id="office-triage", prompt="Вид задачи?",
        output_schema=OUT, priority="interactive", deadline_s=60, schedule="on:task_intake"),
        catalog=CATALOG)
    assert job["version"] == 1
    await save_agent_def(_draft(EXECUTOR, model="claude-sub"), expected_version=1,
                         changed_by="owner", catalog=None)
    agent, assignment = await load_for_run("classify", "vera")
    assert (agent.model, agent.version, agent.connectors) == ("codex-sub", 1, ())
    assert (assignment.priority, assignment.deadline_s) == ("interactive", 60)
    with pytest.raises(AgentNotFound):
        await load_for_run("classify", "sim")


@pytest.mark.asyncio
async def test_assignment_lane_is_checked_for_an_active_agent(sqlite_db):
    await save_agent_def(_draft(SIM_PERSONA, active=True), expected_version=0,
                         changed_by="owner", catalog=CATALOG)
    urgent = AssignmentDraft(assignment_id="u1", agent_def_id="sim-marina", prompt="x",
                             output_schema=OUT, priority="interactive")
    with pytest.raises(InvalidDraft, match="lane"):
        await add_assignment(urgent, catalog=CATALOG)


@pytest.mark.asyncio
async def test_assignment_errors(sqlite_db):
    draft = AssignmentDraft(assignment_id="a1", agent_def_id="ghost", prompt="x",
                            output_schema=OUT)
    with pytest.raises(AgentNotFound):
        await add_assignment(draft, catalog=None)
    await save_agent_def(_draft(EXECUTOR), expected_version=0, changed_by="owner", catalog=None)
    ok = AssignmentDraft(assignment_id="a1", agent_def_id="office-triage", prompt="x",
                         output_schema=OUT)
    await add_assignment(ok, catalog=None)
    with pytest.raises(InvalidDraft):
        await add_assignment(ok, catalog=None)
    for bad in ({"type": "array"}, {"type": "object", "required": 5}):
        with pytest.raises(InvalidDraft):
            await add_assignment(AssignmentDraft(assignment_id="a2",
                                                 agent_def_id="office-triage", prompt="x",
                                                 output_schema=bad), catalog=None)
    with pytest.raises(AgentNotFound):  # выключенный агент не запускается
        await load_for_run("a1", "vera")
    with pytest.raises(AgentNotFound):
        await load_for_run("nope", "vera")
    with pytest.raises(AgentNotFound):
        await get_agent_view("ghost")
