"""Стандартные промты проектов: IT STEP ведётся в памяти, задачи только в Jira, правка владельца заменяет их."""
import pytest
from dashboard.console.studio_team import state
from vera_shared.inbox.policy import load_policy
from vera_shared.inbox.project_prompts import (
    DEFAULT_PROJECT,
    DEFAULT_PROMPTS,
    default_project_prompt,
)
from vera_shared.inbox.project_rules import PROJECT_RULES_KIND
from vera_shared.room.jira_only import JiraOnly, require_not_jira_only


@pytest.mark.parametrize("project", ["itstep", "sinos", "sintos", "sintegrum", "sinhrm"])
def test_jira_project_default_keeps_memory_in_its_own_project(project):
    text = default_project_prompt(project)
    assert "в память" in text and "Jira" in text and "не заводи" in text
    assert "по этому проекту" in text
    assert "IT STEP" not in text and "SinOS" not in text
    assert text.endswith(DEFAULT_PROJECT)


def test_other_projects_keep_general_default():
    assert default_project_prompt("sim") == DEFAULT_PROJECT
    assert default_project_prompt(None) == DEFAULT_PROJECT
    assert set(DEFAULT_PROMPTS) == {"itstep", "sinos", "sintos", "sintegrum", "sinhrm"}


@pytest.mark.asyncio
async def test_policy_uses_default_then_owner_text(sqlite_db):
    for agent in ("dispatcher", "pm"):
        policy = await load_policy("IT STEP", agent)
        assert policy.allowed and default_project_prompt("itstep") in policy.prompt
    await state.put(PROJECT_RULES_KIND, "itstep", {"text": "Только читать и писать факты в память"})
    edited = await load_policy("itstep", "pm")
    assert "Только читать" in edited.prompt
    assert "Jira" not in edited.project_rules  # скрытой добавки из кода нет
    assert edited.receipt["project_version"] != (await load_policy("sim", "pm")).receipt["project_version"]


@pytest.mark.asyncio
async def test_sim_has_no_work_rule(sqlite_db):
    assert (await load_policy("sim", "pm")).project_rules == DEFAULT_PROJECT


def test_hard_guard_does_not_depend_on_prompt():
    with pytest.raises(JiraOnly):
        require_not_jira_only("IT STEP")
