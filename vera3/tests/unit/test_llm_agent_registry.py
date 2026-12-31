"""End-to-end registry contract with SQLite and an isolated broker transport."""
from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from vera_shared.llm import agent_registry as ar
from vera_shared.llm import broker_client as bc
from vera_shared.llm import broker_conn as conn
from vera_shared.llm import broker_job_calls as jc
from vera_shared.llm.employee_roles import READER_RULES, ROLE_BY_TOOL, ROLES

pytestmark = pytest.mark.asyncio


async def test_catalog_and_compare_and_swap(sqlite_db):
    rows = await ar.list_agents()
    assert {r["id"] for r in rows} == set(ar.TEMPLATES)
    assert all(r["name"] and r["workflow"] and r["version"] == 0 and r["prompt"].strip() for r in rows)
    first = await ar.save_prompt("pm", "Задание менеджеру", 0)
    assert first["version"] == 1
    for key, version in [("pm", 0), ("pm", 2), ("dispatcher", 1)]:
        with pytest.raises(RuntimeError):
            await ar.save_prompt(key, "Другой вариант", version)
    saved = await ar.save_prompt("pm", "Уточнять входные данные", 1)
    assert saved == await ar.get_agent("pm")
    assert saved in await ar.list_agents()
    with pytest.raises(KeyError):
        await ar.get_agent("missing")
    for value, version in [(" ", 0), ("a" * 20001, 0), ("x", False), ("x", -1)]:
        with pytest.raises(ValueError):
            await ar.save_prompt("pm", value, version)
    for invalid in ("No fields", "{n.__class__}", "{n!s}", "{n:10000000}", "{extra}", "{n"):
        with pytest.raises(ValueError):
            await ar.save_prompt("triage-batch", invalid, 0)


async def test_russian_instructions_preserve_system_markers_and_user_edits(sqlite_db):
    import re

    roles = await ar.list_roles()
    tools = {tool["id"]: tool for role in roles for tool in role["tools"]}
    assert set(tools) == set(ar.CATALOG)
    for row in [*roles, *tools.values()]:
        assert re.search("[А-Яа-яЁё]{3,}", row["prompt"]), row["id"]
        # Source quotes, API keys and short delimiters can remain in English.
        assert not re.search(r"\b(?:[A-Za-z]+[ .\n]+){6}[A-Za-z]+\b", row["prompt"]), row["id"]
    assert tools["pair-roles"]["fields"] == ["pack", "predicates"]
    assert tools["pair-roles"]["prompt"].endswith("Evidence pack (JSON):\n{pack}")
    assert tools["rel-extract"]["fields"] == ["body", "preds"]
    assert tools["rel-verify"]["fields"] == ["claim", "text"]
    custom = tools["search"]["prompt"] + "\nKeep this custom note verbatim."
    await ar.save_prompt("search", custom, 0)
    assert (await ar.get_agent("search"))["prompt"] == custom


async def test_registry_renders_dynamic_data_once(sqlite_db):
    for agent in ar.DYNAMIC:
        info = await ar.get_agent(agent)
        values = dict.fromkeys(info["fields"], "data-{untouched}")
        assert values
        old = info["prompt"].format(**values)
        await ar.save_prompt(agent, "Edited " + info["prompt"], 0)
        payload = {"messages": [{"role": "user", "content": old}, {"role": "user", "content": old}]}
        result = await ar.prepare_payload(agent, payload, template_vars=values)
        identity = {"operation_owner": "dispatcher", "operation": "triage-batch"} if agent == "triage-batch" else {}
        assert result["labels"] == {"office_runtime": "vera", "agent": agent, "prompt_version": "1", "employee": ROLE_BY_TOOL[agent],
                                    "employee_version": "0", "tool_version": "1", **identity}
        assert result["messages"][0]["content"] == ROLES[ROLE_BY_TOOL[agent]][1] + "\n\nEdited " + old
        assert result["messages"][1] == payload["messages"][0] == payload["messages"][1]
        assert "data-{untouched}" not in (await ar.get_agent(agent))["prompt"]
    with pytest.raises(ValueError):
        await ar.prepare_payload("identity", payload)


@pytest.mark.parametrize(("agent", "operation"), [
    ("dispatcher", "decision"), ("triage", "triage"), ("triage-batch", "triage-batch")])
async def test_dispatcher_operations_carry_server_identity(sqlite_db, agent, operation):
    spoof = {"operation_owner": "finance", "operation": "x", "custom": "keep", "agent": "other"}
    values = dict.fromkeys((await ar.get_agent(agent))["fields"], "v")
    original = ar.TEMPLATES[agent].format_map(values)
    runtime = await ar.get_agent(agent, runtime=True)
    assert (runtime["operation_owner"], runtime["operation"]) == ("dispatcher", operation)
    for edited in (False, True):  # штатный текст и сохранённая версия: метки и версия согласованы
        payload = {"messages": [{"role": "user", "content": original}], "max_tokens": 5, "labels": dict(spoof)}
        result = await ar.prepare_payload(agent, payload, template_vars=values)
        assert result["labels"]["operation_owner"] == "dispatcher" and result["labels"]["operation"] == operation
        assert result["labels"]["agent"] == agent and result["labels"]["employee"] == ROLE_BY_TOOL[agent]
        assert result["labels"]["custom"] == "keep" and result["max_tokens"] == 5
        assert result["labels"]["prompt_version"] == str(int(edited))
        assert spoof["operation_owner"] == "finance"  # входной словарь не изменён
        if not edited:
            await ar.save_prompt(agent, ar.TEMPLATES[agent] + "\nПравка", 0)


async def test_other_operations_have_no_dispatcher_identity(sqlite_db):
    for agent in ("finance", "pm", "otk", "studio"):
        assert "operation_owner" not in await ar.get_agent(agent, runtime=True)
    result = await ar.prepare_payload("finance", {"messages": [
        {"role": "system", "content": ar.TEMPLATES["finance"]}, {"role": "user", "content": "x"}]})
    assert "operation_owner" not in result["labels"] and "operation" not in result["labels"]
    spoof = {"operation_owner": "dispatcher", "operation": "triage", "custom": "keep"}
    for agent in ("finance", "pm", "otk"):
        messages = [{"role": "system", "content": ar.TEMPLATES[agent]}, {"role": "user", "content": "x"}]
        result = await ar.prepare_payload(agent, {"messages": messages, "labels": dict(spoof)})
        assert "operation_owner" not in result["labels"] and "operation" not in result["labels"]
        assert result["labels"]["custom"] == "keep" and result["labels"]["agent"] == agent
    studio = await ar.prepare_payload("studio", {"labels": dict(spoof), "messages": [
        {"role": "system", "content": "P"}, {"role": "user", "content": "T"}]})
    assert "operation_owner" not in studio["labels"] and studio["labels"]["custom"] == "keep"


async def test_multimodal_and_studio_context(sqlite_db):
    vision = "media-vision"
    await ar.save_prompt(vision, "Describe image", 0)
    image = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}
    old = {"type": "text", "text": ar.TEMPLATES[vision]}
    result = await ar.prepare_payload(vision, {"messages": [{"role": "user", "content": [old, image]}]})
    assert result["messages"][0]["content"] == [{"type": "text", "text": ROLES["transcriber"][1] + "\n\nDescribe image"}, image]
    assert old["text"] == ar.TEMPLATES[vision]
    messages = [{"role": "system", "content": "Persona"}, {"role": "user", "content": "Task"}]
    result = await ar.prepare_payload("studio", {"labels": {"agent": "staff-x"}, "messages": messages})
    assert result["labels"] == {"office_runtime": "vera", "agent": "staff-x", "registry_agent": "studio", "prompt_version": "0",
                                "employee": "analyst", "employee_version": "0", "tool_version": "0"}
    assert result["messages"][1:] == messages
    for invalid in ([], messages[:1], messages):
        with pytest.raises(ValueError):
            await ar.prepare_payload("pm", {"messages": invalid})


async def test_unknown_or_unbound_agent_cannot_submit(sqlite_db, monkeypatch):
    post = AsyncMock()
    monkeypatch.setattr(bc, "_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(jc, "_post", post)
    for agent in (None, "", "missing", "pm"):
        with pytest.raises((KeyError, ValueError)):
            await bc.chat_async_via_broker(agent=agent, messages=[{"role": "user", "content": "orphan"}])
    post.assert_not_awaited()


async def test_registry_revision_is_visible_on_next_job(sqlite_db, monkeypatch):
    sent = []

    async def transport(request):
        import json
        sent.append(json.loads(request.content))
        assert request.url.path == "/v1/jobs"
        return httpx.Response(202, json={"job_id": 10})

    monkeypatch.setattr(conn, "BROKER_URL", "https://example.invalid")
    monkeypatch.setattr(jc, "poll_job", AsyncMock(return_value={"text": "done"}))
    monkeypatch.setattr(jc, "_log_usage", AsyncMock())
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        monkeypatch.setattr(bc, "_client", AsyncMock(return_value=http))
        messages = [{"role": "system", "content": "## Цель\n" + ar.TEMPLATES["finance"] + "\nКонтекст"},
                    {"role": "user", "content": "Предложить категорию"}]
        for version in range(2):
            await bc.chat_async_via_broker(agent="finance", messages=messages, workflow="financier",
                                           queue="agent.office", require_queue=True, redact_input=True)
            assert sent[-1]["labels"] == {"office_runtime": "vera", "agent": "finance", "prompt_version": str(version), "employee": "finance",
                                           "employee_version": "0", "tool_version": str(version)}
            if version == 0:
                await ar.save_prompt("finance", "Проверить основание", 0)
    suffix = "\n\n" + READER_RULES + "\nКонтекст"
    assert sent[0]["messages"][0]["content"] == "## Цель\n" + ROLES["finance"][1] + "\n\n" + ar.TEMPLATES["finance"] + suffix
    assert sent[0]["messages"][1] == messages[1]
    assert sent[1]["messages"][0]["content"] == "## Цель\n" + ROLES["finance"][1] + "\n\nПроверить основание" + suffix
    assert sent[1]["messages"][1] == messages[1]


async def test_full_prompt_replacement_preserves_future_role_changes(sqlite_db):
    await ar.save_combined("translator", "translate", "Переводи точно.", 0, 0)
    assert (await ar.get_agent("translate", runtime=True))["prompt"] == "Переводи точно.\n\n" + READER_RULES
    await ar.save_role("translator", "Роль переводчика.", 1)
    data = {"messages": [{"role": "user", "content": ar.TEMPLATES["translate"] + "\nInput"}]}
    rendered = await ar.prepare_payload("translate", data)
    assert rendered["messages"][0]["content"] == "Роль переводчика.\n\nПереводи точно.\n\n" + READER_RULES + "\nInput"


async def test_full_prompt_shared_prefix_requires_consent_and_both_versions(sqlite_db):
    text = "Общее правило\n\nИнструкция"
    with pytest.raises(ValueError):
        await ar.save_combined("secretary", "dispatcher", text, 0, 0)
    with pytest.raises(KeyError):
        await ar.save_combined("translator", "dispatcher", text, 0, 0)
    with pytest.raises(ValueError):
        await ar.save_combined("secretary", "triage-batch", text, 0, 0, shared_prefix="Общее правило")
    assert (await ar.get_agent("dispatcher", runtime=True))["employee_version"] == 0
    await ar.save_combined("secretary", "dispatcher", text, 0, 0, shared_prefix="Общее правило")
    assert (await ar.get_agent("dispatcher", runtime=True))["prompt"] == text
    assert (await ar.get_agent("triage", runtime=True))["prompt"] == "Общее правило\n\n" + ar.TEMPLATES["triage"]
    for versions in [(1, 0), (0, 1)]:
        with pytest.raises(RuntimeError):
            await ar.save_combined("secretary", "dispatcher", text + "!", *versions)
    await ar.save_combined("secretary", "dispatcher", text + "!", 1, 1)
    saved = await ar.get_agent("dispatcher", runtime=True)
    assert (saved["prompt"], saved["employee_version"], saved["tool_version"]) == (text + "!", 1, 2)


# ─── DB-08: рабочая запись агента живёт в процессе 30–60 с ─────────────────


def _counting_sessions(monkeypatch) -> list[int]:
    opened = []
    real = ar.get_session

    def counted():
        opened.append(1)
        return real()

    monkeypatch.setattr(ar, "get_session", counted)
    return opened


async def _edit_from_another_process(agent: str, prompt: str) -> None:
    """Правка в Пульте другого процесса: строка в базе меняется, кэш этого процесса — нет."""
    from vera_shared.db.engine import get_session
    async with get_session() as db:
        db.add(ar.Document(kind=ar.KIND, id=agent, body={"version": 1, "prompt": prompt}))


async def test_runtime_entry_is_read_from_the_database_once_per_ttl(sqlite_db, monkeypatch):
    assert 30 <= ar.RUNTIME_CACHE_TTL_S <= 60
    opened = _counting_sessions(monkeypatch)
    payload = {"messages": [{"role": "user", "content": ar.TEMPLATES["translate"] + "\nInput"}]}
    for _ in range(5):
        await ar.prepare_payload("translate", payload)
    assert len(opened) == 1
    first = await ar.get_agent("translate", runtime=True)
    first["prompt"] = "испорчено вызывающим"
    assert (await ar.get_agent("translate", runtime=True))["prompt"] != "испорчено вызывающим"
    await ar.get_agent("translate")                    # редактор Пульта читает базу всегда
    assert len(opened) == 2


async def test_edit_elsewhere_reaches_the_process_when_the_entry_expires(sqlite_db):
    assert (await ar.get_agent("translate", runtime=True))["tool_version"] == 0
    await _edit_from_another_process("translate", "Переводи дословно.")
    assert (await ar.get_agent("translate", runtime=True))["tool_version"] == 0   # ещё в сроке
    stamp, entry = ar._runtime_cache["translate"]
    ar._runtime_cache["translate"] = (stamp - ar.RUNTIME_CACHE_TTL_S - 1, entry)  # срок вышел
    fresh = await ar.get_agent("translate", runtime=True)
    assert (fresh["tool_version"], fresh["tool_prompt"]) == (1, "Переводи дословно.")


async def test_edit_in_this_process_is_seen_at_once(sqlite_db):
    assert (await ar.get_agent("translate", runtime=True))["tool_version"] == 0
    await ar.save_prompt("translate", "Переводи точно.", 0)
    assert (await ar.get_agent("translate", runtime=True))["tool_prompt"] == "Переводи точно."
    await ar.save_role("translator", "Роль переводчика.", 0)
    assert (await ar.get_agent("translate", runtime=True))["role_prompt"] == "Роль переводчика."
    await ar.save_combined("translator", "translate", "Роль переводчика.\n\nПереводи иначе.", 1, 1)
    assert (await ar.get_agent("translate", runtime=True))["tool_prompt"] == "Переводи иначе."


async def test_a_read_that_started_before_a_save_does_not_cache_the_old_entry(sqlite_db, monkeypatch):
    real = ar.get_session

    def save_meanwhile():
        ar.forget_agents()        # сохранение случилось, пока шло чтение
        return real()

    monkeypatch.setattr(ar, "get_session", save_meanwhile)
    await ar.get_agent("translate", runtime=True)
    assert "translate" not in ar._runtime_cache
