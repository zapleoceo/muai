"""Личный контекст разбора живёт в базе: код общий, промпт с значениями владельца прежний.

Значения здесь вымышленные: настоящие есть только в базе Веры.
"""
from __future__ import annotations

import importlib.util
import re
from datetime import datetime
from pathlib import Path

import pytest
from brain_triage import owner_context, prompts, triage_calls
from brain_triage.owner_context import OwnerContext
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow

VERA3 = Path(__file__).resolve().parents[2]
CONTEXT = (
    "Контекст Димы: Branch Director IT STEP Academy Jakarta (апрель 2026, "
    "проект itstep), переезд в Индонезию/виза, совладелец бара Veranda во "
    "Вьетнаме (проект veranda), жена Аглая и сын Евсей (family), босс "
    "Пётр Синицын (p.sinitsyn@example.org)."
)
FAMILY = "Аглая/Евсей/родители"
OWNER = OwnerContext(context=CONTEXT, family=FAMILY)


def _script():
    path = VERA3 / "scripts" / "triage_owner_context.py"
    spec = importlib.util.spec_from_file_location("triage_owner_context", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _legacy_source() -> str:
    """Прежний prompts.py в той форме, что была до переноса: значения прямо в константах."""
    rules = prompts._TRIAGE_RULES.replace(prompts._FAMILY_RULE, f"family — {FAMILY};")
    return f"_TRIAGE_CONTEXT = (\n    {CONTEXT!r}\n)\n_TRIAGE_RULES = (\n    {rules!r}\n)\n"


def _row(source: str = "gmail", content: str = "письмо") -> EventRow:
    return EventRow(id=7, source=source, source_event_id="g:7", account="box",
                    content_text=content, occurred_at=datetime(2026, 12, 25), metadata_={})


def test_generic_code_has_no_owner_values():
    for template in (prompts.TRIAGE_PROMPT_TEMPLATE, prompts.VOICE_TRIAGE_PROMPT_TEMPLATE,
                     prompts.TRIAGE_BATCH_PROMPT_HEADER):
        assert prompts._TRIAGE_CONTEXT in template
        assert template.count(prompts._FAMILY_RULE) == 1
        assert "Аглая" not in template and "@" not in prompts._TRIAGE_CONTEXT


def test_owner_values_restore_the_legacy_prompt_byte_for_byte():
    script = _script()
    owner, block = script.legacy_owner_context(_legacy_source())
    assert owner == OWNER
    assert script.same_as_legacy(owner, block)
    single = prompts.build_single_prompt(_row(), owner)
    assert CONTEXT + "\n" + prompts._TRIAGE_RULES.replace(prompts._FAMILY_RULE, f"family — {FAMILY};") in single
    batch = prompts.build_batch_prompt([_row("telegram"), _row("telegram")], owner)
    assert CONTEXT in batch and f"family — {FAMILY};" in batch
    assert prompts._TRIAGE_CONTEXT not in batch


def test_without_owner_the_prompt_is_generic_and_unchanged():
    assert prompts.build_single_prompt(_row()) == prompts.TRIAGE_PROMPT_TEMPLATE.format(
        source="gmail", account="box", occurred_at="2026-12-25T00:00:00", content="письмо")


def test_owner_braces_and_letter_text_stay_literal():
    owner = OwnerContext(context="Контекст {source}", family="{n}")
    prompt = prompts.build_batch_prompt([_row(content="family — семья/родители;")], owner)
    assert "Контекст {source}" in prompt and "family — {n};" in prompt
    assert prompt.count("family — семья/родители;") == 1  # текст письма не подменён


def test_legacy_file_must_hold_both_literals():
    with pytest.raises(ValueError):
        _script().legacy_owner_context("_TRIAGE_CONTEXT = 'x'\n")


@pytest.mark.parametrize("body", [None, {}, {"context": "x"}, {"context": " ", "family": "y"},
                                  {"context": "x", "family": 1}, {"context": "x" * 2001, "family": "y"}])
def test_malformed_record_is_an_error(body):
    with pytest.raises(ValueError):
        owner_context.parse_owner_context(body)


@pytest.mark.asyncio
async def test_load_and_save_round_trip(sqlite_db):
    assert await owner_context.load_owner_context() is None
    await owner_context.save_owner_context(OWNER)
    assert await owner_context.load_owner_context() == OWNER
    await owner_context.save_owner_context(OwnerContext(context="Другой", family="семья"))
    assert (await owner_context.load_owner_context()).context == "Другой"


@pytest.mark.asyncio
async def test_broken_record_fails_instead_of_silent_generic_prompt(sqlite_db):
    async with sqlite_db() as s:
        s.add(ConsoleStudioItemRow(kind=owner_context.KIND, id=owner_context.KEY, body={"context": "x"}))
    with pytest.raises(ValueError):
        await owner_context.load_owner_context()


@pytest.mark.asyncio
async def test_triage_call_sends_owner_values_from_the_database(monkeypatch):
    sent = []

    async def owner():
        return OWNER

    async def chat(*, messages, **_):
        sent.append(messages[0]["content"])
        raise RuntimeError("stop")

    async def capability():
        return "chat:fast"

    monkeypatch.setattr(triage_calls, "load_owner_context", owner)
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", capability)
    monkeypatch.setattr(triage_calls, "chat_async", chat)
    with pytest.raises(RuntimeError):
        await triage_calls.triage_one(_row())
    with pytest.raises(RuntimeError):
        await triage_calls.triage_group_batch([_row("telegram")])
    assert len(sent) == 2 and all(CONTEXT in p and FAMILY in p for p in sent)


def test_rule_code_has_no_personal_addresses():
    script = _script()
    service = {"notifications@github.com"}  # адрес сервиса GitHub, не человека
    for rel in script.RULE_FILES:
        body = (VERA3 / rel).read_text(encoding="utf-8")
        assert set(script._EMAIL.findall(body)) <= service, rel


def test_rule_code_has_no_owner_values_from_the_database():
    script = _script()
    terms = script.personal_terms(OWNER)
    assert terms == {"Аглая", "Евсей", "Пётр", "Синицын", "p.sinitsyn@example.org"}
    assert script.leaks(terms) == {}


def test_leak_scan_finds_owner_values_in_code(tmp_path):
    script = _script()
    for rel in script.RULE_FILES:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x = 1\n", encoding="utf-8")
    rel = script.RULE_FILES[0]
    (tmp_path / rel).write_text('X = "Евсей, p.sinitsyn@example.org"\n', encoding="utf-8")
    assert script.leaks(script.personal_terms(OWNER), tmp_path) == {rel: 2}
    assert not re.search("Евсей", (VERA3 / rel).read_text(encoding="utf-8"))
