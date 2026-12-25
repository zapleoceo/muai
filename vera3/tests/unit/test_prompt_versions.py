"""A saved prompt remembers its code template. The agent keeps the saved text until somebody chooses."""
from __future__ import annotations

import pytest
from vera_shared.db.engine import get_session
from vera_shared.llm import agent_registry as ar
from vera_shared.llm import prompt_choice as choice
from vera_shared.llm.employee_roles import ROLES
from vera_shared.llm.prompt_history import fingerprint

pytestmark = pytest.mark.asyncio


async def _runtime() -> str:
    return (await ar.get_agent("translate", runtime=True))["tool_prompt"]


def _release(monkeypatch, text: str) -> str:
    monkeypatch.setitem(ar.TEMPLATES, "translate", text)
    return fingerprint(text)


async def test_new_template_is_reported_but_changes_nothing_until_the_choice(sqlite_db, monkeypatch):
    _release(monkeypatch, "Код 1")
    assert (await ar.get_agent("translate"))["template_state"] == "code"
    saved = await ar.save_prompt("translate", "Моё", 0)
    assert (saved["template_state"], saved["can_undo"]) == ("current", True)
    sha = _release(monkeypatch, "Код 2")
    assert (await ar.get_agent("translate"))["template_state"] == "changed"
    assert await _runtime() == "Моё"
    # Правка своего текста не прячет новую версию.
    assert (await ar.save_prompt("translate", "Моё, точнее", 1))["template_state"] == "changed"
    data = await choice.compare_prompt("tool", "translate")
    assert (data["base"], data["prompt"], data["template"]) == ("Код 1", "Моё, точнее", "Код 2")
    # После выбора тот же процесс сразу работает по новому тексту.
    await choice.choose_prompt("tool", "translate", "take", 2, sha)
    assert await _runtime() == "Код 2"
    await choice.choose_prompt("tool", "translate", "undo", 3)
    assert await _runtime() == "Моё, точнее"
    assert (await ar.get_agent("translate"))["template_state"] == "changed"


async def test_text_adopted_by_the_code_becomes_the_base_of_the_next_edit(sqlite_db, monkeypatch):
    _release(monkeypatch, "Код 1")
    await ar.save_prompt("translate", "Моё", 0)
    _release(monkeypatch, "Моё")
    assert (await ar.save_prompt("translate", "Моё, точнее", 1))["template_state"] == "current"
    assert (await choice.compare_prompt("tool", "translate"))["base"] == "Моё"


async def test_keeping_the_text_accepts_the_template_until_the_next_one(sqlite_db, monkeypatch):
    _release(monkeypatch, "Код 1")
    await ar.save_prompt("translate", "Моё", 0)
    sha = _release(monkeypatch, "Код 2")
    await choice.choose_prompt("tool", "translate", "keep", 1, sha)
    kept = await ar.get_agent("translate")
    assert (kept["prompt"], kept["version"], kept["template_state"]) == ("Моё", 2, "current")
    _release(monkeypatch, "Код 3")
    assert (await choice.compare_prompt("tool", "translate"))["base"] == "Код 2"
    for version, seen in [(2, sha), (1, fingerprint("Код 3"))]:  # шаблон или текст сменились после сравнения
        with pytest.raises(RuntimeError):
            await choice.choose_prompt("tool", "translate", "take", version, seen)


async def test_record_without_a_fingerprint_is_unknown_and_its_text_is_kept(sqlite_db, monkeypatch):
    sha = _release(monkeypatch, "Код")
    async with get_session() as db:
        db.add(ar.Document(kind=ar.KIND, id="translate", body={"version": 4, "prompt": "Старая правка"}))
    old = await ar.get_agent("translate")
    assert (old["template_state"], old["can_undo"]) == ("unknown", False)
    assert (await choice.compare_prompt("tool", "translate"))["base"] is None
    with pytest.raises(choice.NothingToUndo):
        await choice.choose_prompt("tool", "translate", "undo", 4)
    assert (await ar.save_prompt("translate", "Ещё правка", 4))["template_state"] == "unknown"
    await choice.choose_prompt("tool", "translate", "undo", 5)
    assert await _runtime() == "Старая правка"
    await choice.choose_prompt("tool", "translate", "take", 6, sha)
    await choice.choose_prompt("tool", "translate", "undo", 7)
    restored = await ar.get_agent("translate")
    assert (restored["prompt"], restored["template_state"]) == ("Старая правка", "unknown")


async def test_role_instruction_follows_the_same_rules(sqlite_db, monkeypatch):
    name, first = ROLES["translator"]
    await ar.save_combined("translator", "translate", "Переводи.", 0, 0)  # общая часть убрана целиком
    monkeypatch.setitem(ROLES, "translator", (name, "Новая роль"))
    role = next(r for r in await ar.list_roles() if r["id"] == "translator")
    assert (role["prompt"], role["template_state"]) == ("", "changed")
    await choice.choose_prompt("role", "translator", "take", 1, fingerprint("Новая роль"))
    assert (await ar.get_agent("translate", runtime=True))["role_prompt"] == "Новая роль"
    await choice.choose_prompt("role", "translator", "undo", 2)
    assert (await ar.get_agent("translate", runtime=True))["role_prompt"] == ""
    assert (await choice.compare_prompt("role", "translator"))["base"] == first


async def test_undo_refuses_a_text_with_other_placeholders(sqlite_db, monkeypatch):
    template = ar.TEMPLATES["triage-batch"]
    await ar.save_prompt("triage-batch", "Моё " + template, 0)
    await ar.save_prompt("triage-batch", "Моё снова " + template, 1)
    monkeypatch.setitem(ar.TEMPLATES, "triage-batch", "Без переменных")
    with pytest.raises(ValueError):
        await choice.choose_prompt("tool", "triage-batch", "undo", 2)
