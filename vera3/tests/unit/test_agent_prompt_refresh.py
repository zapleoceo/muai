"""Revision migration tests with synthetic instructions and an isolated database."""
from __future__ import annotations

import importlib.util
from hashlib import sha256
from pathlib import Path

import pytest
from dashboard.console.studio_team import seed
from vera_shared.inbox.contracts import REACTIONS
from vera_shared.llm import agent_registry as registry

SUFFIX = "\n\n  Личные правила владельца. Сохранить пробелы.  \n"


def _script():
    path = Path(__file__).resolve().parents[2] / "scripts" / "refresh_agent_prompts.py"
    spec = importlib.util.spec_from_file_location("refresh_agent_prompts", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _fixture():
    script = _script()
    for key in script.BASE:
        old = "Старый текст " + key + (" {n}" if key == "triage-batch" else "")
        script.BASE[key] = (len(old), sha256(old.encode()).hexdigest())
        await registry.save_prompt(key, old + SUFFIX, 0)
    return script


@pytest.mark.asyncio
async def test_refresh_dry_run_preserves_private_rules_and_ignores_unrelated_agents(sqlite_db):
    script = await _fixture()
    await registry.save_prompt("pm", "Оригинал PM", 0)
    assert set((await script.refresh()).values()) == {"would update v1 -> v2"}
    assert (await registry.get_agent("dispatcher"))["version"] == 1
    assert set((await script.refresh(apply=True)).values()) == {"updated v1 -> v2"}
    for key in script.BASE:
        saved = await registry.get_agent(key)
        assert saved["prompt"] == registry.TEMPLATES[key] + SUFFIX
    assert set((await script.refresh(apply=True)).values()) == {"current v2"}
    assert (await registry.get_agent("pm"))["prompt"] == "Оригинал PM"


@pytest.mark.asyncio
async def test_any_edit_or_version_conflict_aborts_the_whole_batch(sqlite_db, monkeypatch):
    script = await _fixture()
    save = registry.save_prompt

    async def conflict(key, *args, **kwargs):
        if key == "triage-batch":
            raise RuntimeError("Prompt changed")
        return await save(key, *args, **kwargs)

    monkeypatch.setattr(registry, "save_prompt", conflict)
    with pytest.raises(RuntimeError, match="Prompt changed"):
        await script.refresh(apply=True)
    for key in script.BASE:
        assert (await registry.get_agent(key))["version"] == 1
    await save("triage", "Изменено вручную", 1)
    with pytest.raises(RuntimeError, match="review required"):
        await script.refresh(apply=True)
    assert (await registry.get_agent("dispatcher"))["version"] == 1


def test_drift_missing_or_edited_prefix_is_never_replaced():
    script = _script()
    for key in script.BASE:
        with pytest.raises(RuntimeError, match="review required"):
            script._replacement(key, {"version": 1, "prompt": "Своя инструкция" + SUFFIX})


def test_handoffs_match_the_real_reactions_and_output_contracts():
    prompts = registry.TEMPLATES
    assert all(code in prompts["dispatcher"] for code in REACTIONS)
    assert "same_task_id" in prompts["dispatcher"]
    assert "зелёного CI" in prompts["pm"] and "ОТК" not in prompts["pm"]
    assert "разработчику" in prompts["otk"]
    assert all(tool in prompts["finance"] for tool in ("owner.ask", "tx.record"))
    assert "применяет владелец" not in prompts["finance"] and "own_accounts" in prompts["finance"]
    assert registry._fields(prompts["triage-batch"]) == ["n"]
    for key in registry.DYNAMIC:
        fields = registry._fields(prompts[key])
        prompts[key].format_map(dict.fromkeys(fields, "input"))


def test_starter_prompts_use_the_authorized_peers_and_preserve_user_edits():
    for slug, name, role, _, zone, initial, _, _, peers in seed.ROLES:
        agent = {"agent_def_id": "staff-" + slug, "name": name, "version": 1,
                 "persona": f"Зона ответственности: {zone}\n{initial}"}
        policy = {"rev": 1, "role": role, "peers": ["staff-" + peer for peer in peers]}
        rendered = seed.team_instruction(agent, policy)
        assert "три приоритетных действия" not in rendered
        assert all(key in rendered for key in policy["peers"])
        edited = seed.team_instruction({**agent, "persona": "Настройки владельца"}, {**policy, "peers": []})
        assert edited.startswith("Настройки владельца\n") and "передачи: нет" in edited
        assert seed._GUIDANCE[slug] not in edited
