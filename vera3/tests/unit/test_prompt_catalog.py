"""Source-level catalogue, transactional approval and isolation of remote edits."""
from unittest.mock import AsyncMock

import pytest
from dashboard.console import prompt_catalog as catalog
from dashboard.console import sniffer
from dashboard.console.inbox import rules_editor
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from vera_shared.llm import agent_registry as registry
from vera_shared.office.agents import builder
from vera_shared.office.agents.draft import agent_draft_from

pytestmark = pytest.mark.asyncio


async def test_inventory_is_read_only_and_local_works_offline(sqlite_db, monkeypatch):
    remote = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(sniffer, "_call", remote)
    await st.put("inbox_project_rules", "vera", {"text": "Project instructions", "previous": "Private"})
    await st.put("inbox_agent_rules", "pm", {"text": "Rules"})
    local = await catalog.list_prompts(local_only=True)
    remote.assert_not_awaited()
    keys = {r["key"] for r in local}
    assert len(keys) == len(local)
    assert {"tool:vera:" + k for k in registry.CATALOG} <= keys
    assert {"role:vera:" + k for k in registry.ROLES} <= keys
    assert {"rules:common", "project:vera", "agent:pm"} <= keys
    assert all(set(r) == {"key", "text", "label", "rev", "kind"} and type(r["rev"]) is str for r in local)
    assert await catalog.list_prompts() == local
    assert await st.rows(registry.KIND) == []
    assert (await catalog.get_prompt("project:vera"))["text"] == "Project instructions"
    for key in ("tool:other:pm", "project:sim", "project:veranda", "agent:../pm", "project:muai",
                "tool:sniffer:missing"):
        with pytest.raises(HTTPException) as exc:
            await catalog.get_prompt(key)
        assert exc.value.status_code == (503 if "sniffer" in key else 404)


async def test_atomic_approval_and_conflicts(sqlite_db):
    role = "role:vera:" + next(iter(registry.ROLES))
    keys = ["rules:common", "tool:vera:draft", role]
    await st.put("inbox_project_rules", "vera", {"text": "Rules"})
    keys.extend(("project:vera", "agent:pm"))
    original = {key: await catalog.get_prompt(key) for key in keys}
    with pytest.raises(ZeroDivisionError):
        async with st.atomic():
            for key in keys:
                saved = await catalog.save_prompt(key, original[key]["rev"], "Version one")
                assert saved == await catalog.get_prompt(key)
            raise ZeroDivisionError
    for key in keys:
        assert original[key] == await catalog.get_prompt(key)
        saved = await catalog.save_prompt(key, original[key]["rev"], "Approved")
        assert saved["text"] == "Approved" and saved["rev"] != original[key]["rev"]
        with pytest.raises(HTTPException) as exc:
            await catalog.save_prompt(key, original[key]["rev"], "Overwrite")
        assert exc.value.status_code == 409
    await rules_editor.revert_rules_document(rules_editor.rules_document("vera"))
    assert (await catalog.get_prompt("project:vera"))["text"] == "Rules"
    with pytest.raises(HTTPException) as exc:
        await catalog.save_prompt("tool:vera:triage-batch", "0", "No fields")
    assert exc.value.status_code == 422


async def test_sniffer_checked_without_local_lock(sqlite_db, monkeypatch):
    row = {"id": "finance", "name": "Finance", "workflow": "finance", "queue": None,
           "version": 3, "prompt": "Before"}
    remote = AsyncMock(side_effect=[{"items": [row]}, {**row, "version": 4, "prompt": "After"}])
    monkeypatch.setattr(sniffer, "_call", remote)
    key = "tool:sniffer:finance"
    async with st.atomic():
        with pytest.raises(HTTPException):
            await catalog.save_prompt(key, "3", "After")
    remote.assert_not_awaited()
    saved = await catalog.save_prompt(key, "3", "After")
    assert saved["rev"] == "4" and saved["text"] == "After"
    remote.assert_awaited_with("update_broker_agent", {"agent_id": "finance", "prompt": "After", "expected_version": 3})


async def test_studio_does_not_reschedule_or_rebind(sqlite_db):
    draft = agent_draft_from("tester", {"app": "vera", "model": "codex-sub/test", "name": "Tester",
                                        "persona": "Initial", "active": False})
    await builder.save_agent_def(draft, expected_version=0, changed_by="tester", catalog=None)
    base = {"agent": "tester", "review": True, "prompt": "First", "version": 1, "policy": 0}
    await st.put("plan", "daily", {"rev": 1, "title": "Daily", "next": "future",
                                   "steps": [base, {**base, "prompt": "Second"}]})
    await st.put("dep_duty", "listen", {"title": "Incoming", "rev": 1, **base, "next": "original"})
    for key in ("policy:tester", "duty:listen", "plan:daily:0", "persona:tester"):
        current = await catalog.get_prompt(key)
        saved = await catalog.save_prompt(key, current["rev"], "Changed")
        assert saved == await catalog.get_prompt(key)
    plan = await st.require("plan", "daily")
    assert plan["next"] == "future" and plan["steps"][1]["prompt"] == "Second"
    assert plan["steps"][0] == {**base, "prompt": "Changed"}
    assert (await st.require("dep_duty", "listen"))["next"] == "original"
    with pytest.raises(HTTPException) as exc:
        await catalog.save_prompt("plan:daily:1", "1", "Changed")
    assert exc.value.status_code == 409

async def test_empty_persona_and_guarded_zone(sqlite_db):
    for key, persona in (("no-text", None), ("with-zone", "Зона ответственности: Тест\nТекст")):
        draft = agent_draft_from(key, {"app": "vera", "model": "codex-sub/test", "name": "Tester",
                                      "persona": persona, "active": False})
        await builder.save_agent_def(draft, expected_version=0, changed_by="tester", catalog=None)
    keys = {p["key"] for p in await catalog.list_prompts(local_only=True)}
    assert "persona:no-text" not in keys
    assert "persona:with-zone" in keys
    with pytest.raises(HTTPException) as exc:
        await catalog.save_prompt("persona:with-zone", "1", "Перезаписать область")
    assert exc.value.status_code == 422
    assert (await catalog.get_prompt("persona:with-zone"))["rev"] == "1"


async def test_only_one_approval_can_win(sqlite_db):
    import asyncio

    key = "rules:common"
    current = await catalog.get_prompt(key)
    results = await asyncio.gather(*(catalog.save_prompt(key, current["rev"], value)
                                     for value in ("A", "B")), return_exceptions=True)
    assert len([r for r in results if isinstance(r, HTTPException) and r.status_code == 409]) == 1
    assert (await catalog.get_prompt(key)) in results
