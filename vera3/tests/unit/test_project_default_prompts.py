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

pytestmark = pytest.mark.asyncio


def test_itstep_default_says_memory_and_jira():
    text = default_project_prompt("itstep")
    assert "в память" in text and "Jira" in text and "не заводи" in text
    assert default_project_prompt("sinos") == text
    assert text.endswith(DEFAULT_PROJECT)


def test_other_projects_keep_general_default():
    assert default_project_prompt("sim") == DEFAULT_PROJECT
    assert default_project_prompt(None) == DEFAULT_PROJECT
    assert set(DEFAULT_PROMPTS) == {"itstep", "sinos"}


async def test_policy_uses_default_then_owner_text(sqlite_db):
    for agent in ("dispatcher", "pm"):
        policy = await load_policy("IT STEP", agent)
        assert policy.allowed and default_project_prompt("itstep") in policy.prompt
    await state.put(PROJECT_RULES_KIND, "itstep", {"text": "Только читать и писать факты в память"})
    edited = await load_policy("itstep", "pm")
    assert "Только читать" in edited.prompt
    assert "Jira" not in edited.project_rules  # скрытой добавки из кода нет
    assert edited.receipt["project_version"] != (await load_policy("sim", "pm")).receipt["project_version"]


async def test_sim_has_no_work_rule(sqlite_db):
    assert (await load_policy("sim", "pm")).project_rules == DEFAULT_PROJECT


def test_hard_guard_does_not_depend_on_prompt():
    with pytest.raises(JiraOnly):
        require_not_jira_only("IT STEP")
