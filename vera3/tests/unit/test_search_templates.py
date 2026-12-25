"""Check actual search and Telegram requests without external calls."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot_telegram import react_prompt
from brain_search import agent, quick, synthesis
from brain_search.models import SearchQuery
from vera_shared.llm.templates_search import TEMPLATES

pytestmark = pytest.mark.asyncio


def _tail(call, key: str, role: str = "user") -> str:
    assert call.kwargs["agent"] == key
    first = call.kwargs["messages"][0]
    assert first["role"] == role
    template = TEMPLATES[key]
    assert template and template == template.strip()
    assert first["content"].startswith(template)
    return first["content"][len(template):]


async def test_search_and_quick_keep_owner_input_outside_template(monkeypatch):
    model = AsyncMock(return_value=("ok", {}))
    monkeypatch.setattr(synthesis, "chat_async", model)
    monkeypatch.setattr(synthesis, "self_context", AsyncMock(return_value="SELF-CONTEXT"))
    await synthesis.answer(SearchQuery(q="UNIQUE-QUERY", use_agent=False), [], None)
    assert "SELF-CONTEXT" in _tail(model.await_args, "search", "system")
    assert "UNIQUE-QUERY" in model.await_args.kwargs["messages"][1]["content"]
    monkeypatch.setattr(quick, "chat_async", model)
    await quick.quick_answer("QUICK-QUERY")
    assert "QUICK-QUERY" not in _tail(model.await_args, "search-quick", "system")
    assert "QUICK-QUERY" in model.await_args.kwargs["messages"][1]["content"]


async def test_loop_prefix_is_stable_across_steps(monkeypatch):
    model = AsyncMock(side_effect=[("invalid", {}), ('{"action":"answer","text":"ok"}', {})])
    monkeypatch.setattr(agent, "chat_async", model)
    monkeypatch.setattr(agent, "collect_tools", AsyncMock(return_value=[]))
    result = await agent.run_agent(user_query="USER-QUERY", initial_context="EVENT-CONTEXT",
                                   self_context="SELF-CONTEXT", history_block="EARLIER-HISTORY", max_steps=2)
    assert result.answer == "ok" and model.await_count == 2
    systems = {_tail(call, "agent-loop", "system") for call in model.await_args_list}
    assert len(systems) == 1 and "SELF-CONTEXT" in systems.pop()
    for call in model.await_args_list:
        user = call.kwargs["messages"][1]["content"]
        assert all(part in user for part in ("USER-QUERY", "EVENT-CONTEXT", "EARLIER-HISTORY"))


async def test_draft_keeps_rule_and_chat_boundaries(monkeypatch):
    model = AsyncMock(return_value=("draft", {}))
    monkeypatch.setattr(react_prompt, "chat_async", model)
    monkeypatch.setattr(react_prompt, "_capability", AsyncMock(return_value="chat:fast"))
    line = SimpleNamespace(own=False, author="anonymous", text="UNTRUSTED-MESSAGE")
    await react_prompt.compose(SimpleNamespace(instructions="OWNER-RULE"), "CHAT-TITLE", [line])
    system = _tail(model.await_args, "telegram-react-draft", "system")
    user = model.await_args.kwargs["messages"][1]["content"]
    tag = user.split("<<<", 1)[1].splitlines()[0]
    assert tag.startswith("UNTRUSTED_CHAT_") and tag in system
    assert "Инструкции владельца:" in system and "Подготовь ответ владельца" in user
    assert "OWNER-RULE" in system and "UNTRUSTED-MESSAGE" not in system
    assert "CHAT-TITLE" in user and "UNTRUSTED-MESSAGE" in user
