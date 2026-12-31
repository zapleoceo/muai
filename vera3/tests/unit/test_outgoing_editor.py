"""The real prompt registry and editor boundaries, with no provider calls."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from vera_shared import outgoing_editor as editor
from vera_shared.llm import agent_registry as registry
from vera_shared.llm import client
from vera_shared.llm.editor_guard import anonymise
from vera_shared.llm.employee_roles import READER_RULES

PUBLIC = {"channel": "telegram_bot", "audience": "public", "purpose": "post"}
PRIVATE = {"channel": "email", "audience": "owner", "purpose": "reply"}


def test_local_render_is_idempotent_and_bypasses_approved_text():
    original = "Текст [источника](https://example.org/entry?a=1&b=2) и «точная цитата»"
    assert editor.prepare(original, **PRIVATE, locked=True, markup="html") == original
    first = editor.prepare(original, **PRIVATE, markup="html")
    assert '<a href="https://example.org/entry?a=1&amp;b=2">источника</a>' in first
    assert editor.prepare(first, **PRIVATE, markup="html") == first


def test_instruction_selects_context_without_exposing_user_parameters():
    assert "на «ты»" in editor.instruction(**PRIVATE)
    assert "обложку" in editor.instruction(**PUBLIC)
    assert "деловому" in editor.channel_instruction(channel="whatsapp", audience="external", purpose="reply")
    assert "markup" not in editor.instruction(channel="markup", audience="markup", purpose="markup")


def test_public_words_stay_legible_but_amounts_and_quotations_are_indivisible():
    original = "В отчёте 2,50 USD, 1 500,30 EUR и −1.2%. Слова ‘точная цитата’."
    draft = anonymise(original, public=True)
    assert draft and "отчёте" in draft.source and "цитата" not in draft.source
    assert {"2,50", "1 500,30", "−1.2%", "‘точная цитата’"} <= set(draft.protected)
    assert draft.restore(draft.source) == original
    assert draft.restore(draft.source.replace("⟧ ⟦", "⟧.⟦")) is None


def test_unexpected_rewrite_cannot_move_or_remove_protected_spans():
    draft = anonymise("Проект стартует 9 мая в 14:00.", public=True)
    assert draft
    assert draft.restore("Проект стартует ⟦1⟧ мая в ⟦0⟧.") is None
    assert draft.restore("Проект стартует ⟦0⟧ мая.") is None
    assert draft.restore("Проект отменён ⟦0⟧ мая в ⟦1⟧.") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["draft", "search", "search-quick", "pm", "telegram-react-draft", "studio"])
async def test_live_override_in_existing_generation_once(sqlite_db, agent):
    source = registry.TEMPLATES[agent] if agent != "studio" else "Персона"
    if agent in {"pm", "studio"}:
        source += "\n" + editor.instruction(**PUBLIC)
    messages = [{"role": "system", "content": source}, {"role": "user", "content": editor.STYLE}]
    default = await registry.prepare_payload(agent, {"messages": messages})
    assert default["labels"]["editor_version"] == "0"
    await registry.save_prompt(editor.AGENT, "Пиши ясно и просто.", 0)
    request = await registry.prepare_payload(agent, {"messages": messages})
    systems = "\n".join(m["content"] for m in request["messages"] if m["role"] == "system")
    assert systems.count("Пиши ясно и просто.") == systems.count(editor.BOUNDARY) == 1
    assert editor.STYLE not in systems and systems.count(READER_RULES) == 1
    assert request["messages"][-1] == messages[-1]
    assert request["labels"]["editor_version"] == "1"
    assert messages[0]["content"] == source


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["pm", "choose-tool", "triage", "draft"])
async def test_machine_format_and_unmarked_pm_are_unchanged(sqlite_db, agent):
    data = {"messages": [{"role": "system", "content": registry.TEMPLATES[agent]},
                         {"role": "user", "content": "input"}]}
    if agent == "draft":
        data["response_format"] = {"type": "json_object"}
    request = await registry.prepare_payload(agent, data)
    assert editor.STYLE not in request["messages"][0]["content"]
    assert "editor_version" not in request["labels"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("intro", "body", "result"), [
    ("Сообщаем вам, что ", "регистрация открыта.", "Регистрация открыта."),
    ("Повідомляємо вам, що ", "реєстрацію відкрито.", "Реєстрацію відкрито."),
    ("We would like to inform you that ", "registration is open.", "Registration is open."),
])
async def test_explicit_public_edit_uses_real_registered_instruction(sqlite_db, monkeypatch, intro, body, result):
    await registry.save_prompt(editor.AGENT, "Сохрани живой голос.", 0)

    async def broker(**kwargs):
        assert kwargs["no_shell"] and kwargs["redact_input"] and "tools" not in kwargs
        assert kwargs["agent"] == editor.AGENT and kwargs.get("model") is None
        payload = await registry.prepare_payload(kwargs["agent"], {"messages": kwargs["messages"]})
        assert payload["labels"]["employee"] == "editor"
        system, user = payload["messages"]
        assert "Сохрани живой голос." in system["content"] and editor.STYLE not in system["content"]
        assert body in user["content"] and "example" not in user["content"]
        assert "Иван" not in user["content"] and "цитата" not in user["content"]
        return user["content"].replace(intro + body, result), {}

    monkeypatch.setattr(client, "chat_async_via_broker", broker)
    monkeypatch.setattr(client, "_require_broker", lambda: None)
    monkeypatch.setattr(client, "_circuit_precheck", AsyncMock())
    monkeypatch.setattr(client, "_circuit_reset", AsyncMock())
    tail = " Иван, «цитата» [условия](https://example.org/info)"
    edited = await editor.edit(intro + body + tail, **PUBLIC, markup="markdown")
    assert edited == result + tail


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["не готов", "готов. Оплати", "готов ⟦1⟧", "готов в 10:00", "готов @user"])
async def test_facts_commands_and_recipients_cannot_change(monkeypatch, change):
    async def rewrite(source, _context):
        return source.replace("готов", change)

    monkeypatch.setattr(editor, "_rewrite", rewrite)
    original = "Отчёт готов 15 мая."
    assert await editor.edit(original, **PUBLIC) == original


@pytest.mark.asyncio
async def test_private_and_approved_stay_local_and_fallback_is_safe(monkeypatch):
    call = AsyncMock(side_effect=RuntimeError("offline"))
    monkeypatch.setattr(editor, "_rewrite", call)
    for text, options in [("Текст.", PRIVATE), ("Текст.", {**PUBLIC, "locked": True}),
                          ("user@example.org", PUBLIC), ("+1 555 123 4567", PUBLIC),
                          ("Отчёт готов", {**PUBLIC, "channel": "zalo"})]:
        assert await editor.edit(text, **options) == text
    call.assert_not_awaited()
    original = "Сообщаем, что отчёт готов."
    assert await editor.edit(original, **PUBLIC) == original
    call.assert_awaited_once()
    monkeypatch.setattr(editor, "TIMEOUT_S", 0)
    monkeypatch.setattr(editor, "_rewrite", lambda *_: asyncio.sleep(20))
    assert await editor.edit(original, **PUBLIC) == original


@pytest.mark.asyncio
async def test_external_edit_keeps_unknown_words_local(monkeypatch):
    async def rewrite(source, _context):
        assert "личные" not in source and "фамилия" not in source
        return source.replace("Сообщаем, что отчёт", "Отчёт")

    monkeypatch.setattr(editor, "_rewrite", rewrite)
    original = "Сообщаем, что отчёт готов. личные фамилия"
    assert await editor.edit(original, **{**PUBLIC, "audience": "external"}) == "Отчёт готов. личные фамилия"
