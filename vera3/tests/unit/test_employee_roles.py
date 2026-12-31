"""Employee instructions are reusable, versioned and isolated from tool configuration."""
from __future__ import annotations

import pytest
from console_kit import client, console_app
from vera_shared.llm import agent_registry as registry
from vera_shared.llm.employee_roles import (
    READER_RULES,
    ROLE_BY_TOOL,
    ROLES,
    role_for_tool,
)
from vera_shared.outgoing_editor import EMBED

pytestmark = pytest.mark.asyncio
PATH = "/console/api/agents/roles"


async def test_roles_cover_the_actual_tool_registry_once(sqlite_db):
    items = await registry.list_roles()
    assert {entry["id"] for entry in items} == set(ROLES)
    tools = [tool["id"] for entry in items for tool in entry["tools"]]
    assert len(tools) == len(set(tools))
    assert set(tools) == set(registry.CATALOG) == set(registry.TEMPLATES) == set(ROLE_BY_TOOL)
    assert all(entry["tools"] and entry["prompt"] and entry["version"] == 0 for entry in items)
    assert role_for_tool("dispatcher") == role_for_tool("draft") == "secretary"
    assert role_for_tool("translate") == "translator"
    assert role_for_tool("unconnected") is None
    assert {role_for_tool(t) for t in ("search", "search-quick", "agent-loop", "embedding")} == {"investigator"}


async def test_api_only_owner_can_edit_one_role_and_never_the_tool(sqlite_db):
    app = console_app()
    update = {"project": "vera", "id": "pm", "prompt": "Моя цель", "expected_version": 0}
    async with client(app, signed_in=False) as api:
        assert (await api.get(PATH)).status_code == 401
        assert (await api.post(PATH, json=update)).status_code == 401
    async with client(app) as api:
        page = await api.get(PATH)
        assert page.headers["cache-control"].startswith("no-store")
        roles = page.json()["items"]
        assert len(roles) == len(ROLES) == 10
        assert {row["id"] for row in roles} == set(ROLES)
        assert [t["id"] for row in roles if row["id"] == "editor" for t in row["tools"]] == ["outgoing-editor"]
        assert (await api.post(PATH, json=update, headers={"origin": "https://invalid.example"})).status_code == 403
        for bad in [{"project": "sniffer"}, {"project": "sim"}, {"tools": []}, {"id": "../role"},
                    {"prompt": " "}, {"prompt": "x" * 20001}, {"expected_version": True}]:
            assert (await api.post(PATH, json={**update, **bad})).status_code == 422
        assert (await api.post(PATH, json={**update, "id": "dispatcher"})).status_code == 404
        item = (await api.post(PATH, json=update)).json()["item"]
        assert item["prompt"] == "Моя цель" and item["version"] == 1 and item["name"] == ROLES["pm"][0]
        assert item["tools"] == [{"project": "vera", **await registry.get_agent("pm"), "code_rules": 2}]
        assert item["tools"][0]["version"] == 0 and item["tools"][0]["prompt"] != item["prompt"]
        assert (await api.post(PATH, json=update)).status_code == 409
        tool = await api.post("/console/api/agents/prompts", json={**update, "prompt": "Мой инструмент"})
        assert tool.status_code == 200 and tool.json()["version"] == 1
        runtime = await registry.get_agent("pm", runtime=True)
        assert runtime["prompt"] == "Моя цель\n\nМой инструмент\n\n" + READER_RULES
        assert runtime["version"] == 2**32 + 1


async def test_literal_role_prompt_and_dynamic_tool_rendering_are_separate(sqlite_db):
    role_prompt = "Общие правила {n} и {a.b}."
    await registry.save_role("secretary", role_prompt, 0)
    await registry.save_prompt("triage-batch", "Получено {n} событий", 0)
    original = registry.TEMPLATES["triage-batch"].format(n=5)
    result = await registry.prepare_payload("triage-batch", {
        "labels": {"employee": "pm", "employee_version": "42", "custom": "keep"},
        "messages": [{"role": "user", "content": original}]}, template_vars={"n": 5})
    assert result["messages"][0]["content"] == role_prompt + "\n\nПолучено 5 событий"
    assert result["labels"] == {"office_runtime": "vera", "agent": "triage-batch", "employee": "secretary", "employee_version": "1",
                                "prompt_version": str(2**32 + 1), "custom": "keep",
                                "operation_owner": "dispatcher", "operation": "triage-batch"}
    assert divmod(int(result["labels"]["prompt_version"]), 2**32) == (1, 1)
    for tool in ("choose-tool", "draft", "dispatcher"):
        runtime = await registry.get_agent(tool, runtime=True)
        suffix = "\n\n" + READER_RULES if tool == "draft" else ""
        assert runtime["prompt"] == role_prompt + "\n\n" + registry.TEMPLATES[tool] + suffix
        assert runtime["version"] == 2**32
    assert (await registry.get_agent("finance", runtime=True))["version"] == 0


@pytest.mark.parametrize(("tool", "role"), [
    ("choose-tool", "secretary"), ("translate", "translator"), ("draft", "secretary"),
    ("search-quick", "investigator"), ("search", "investigator"), ("agent-loop", "investigator"),
])
async def test_selected_tool_receives_its_employee_and_the_actual_task(sqlite_db, tool, role):
    messages = [{"role": "system", "content": registry.TEMPLATES[tool]},
                {"role": "user", "content": "Задание владельца"}]
    sent = await registry.prepare_payload(tool, {"messages": messages})
    suffix = "" if tool == "choose-tool" else "\n\n" + READER_RULES
    if tool in EMBED:
        suffix += "\n\n" + EMBED[tool]
    assert sent["messages"][0]["content"] == ROLES[role][1] + "\n\n" + registry.TEMPLATES[tool] + suffix
    assert sent["messages"][1] == messages[1]
    assert sent["labels"]["employee"] == role and sent["labels"]["agent"] == tool


async def test_qa_receives_review_scope_and_reason_in_broker_request(sqlite_db):
    original = registry.TEMPLATES["otk"] + "\nПравила проекта"
    request = await registry.prepare_payload("otk", {
        "messages": [{"role": "system", "content": original}, {"role": "user", "content": "Проверить PR"}]})
    prompt = request["messages"][0]["content"]
    expected_role = "Ты проверяешь одно изменение по цели карточки. Что именно смотреть и что отвечать, сказано ниже."
    assert prompt == expected_role + "\n\n" + original
    assert "раз в час" not in prompt and "лимиты подписок" not in prompt
    assert request["messages"][1]["content"] == "Проверить PR"
