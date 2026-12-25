"""Проект записи микрофона: что видит модель и куда ведёт её ответ. Все фрагменты придуманы."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from typing import Any

import pytest

sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "..", "services", "brain-triage", "src",
))

from brain_triage import triage_calls
from brain_triage.prompts import (
    _VOICE_NOTE,
    TRIAGE_PROMPT_TEMPLATE,
    build_single_prompt,
)
from dashboard.console.inbox.policy import work
from vera_shared.db.models import EventRow
from vera_shared.inbox.policy import QUESTION, resolve_project

WORK_WINDOW = "Оргструктура · Sintegrum OS - Google Chrome"
PLAIN_WINDOW = "Форма отчёта - Google Chrome"
ACADEMY = "Обсудили набор студентов в академию IT STEP и карточку лида в Sintegrum."
PULT = "Дима просит PM разобрать входящие в Пульте и сгруппировать карточки, ждущие лимита модели."
FINANCE_ACADEMY = "Правили урок Академии финансовой грамотности и страницу для её учеников."
CYRILLIC_ACADEMY = "Академия в Джакарте: обсудили группы, лидов и должников."
UNCLEAR = "Договорились вернуться к вопросу завтра."


def _event(ident: int, text: str, window: str, source: str = "voice") -> EventRow:
    return EventRow(
        id=ident, source=source, account="laptop", category="conversation",
        content_text=f"{text}\n\nГде: {window}", occurred_at=datetime(2026, 1, 1),
        metadata_={"window_title": window},
    )


def _inbox_row(event: EventRow, triage: dict[str, Any]) -> dict[str, Any]:
    return {"id": event.id, "source": event.source, "account": event.account, "meta": event.metadata_,
            "content": event.content_text, "project": triage["project"], "triage": triage}


@pytest.fixture
def model(monkeypatch):
    """Подменяет Брокер: отдаёт заданные проекты по порядку и запоминает промпты."""
    prompts: list[str] = []
    answers: list[str] = []

    async def chat(messages, **_):
        prompts.append("\n".join(m["content"] for m in messages))
        return json.dumps({"project": answers.pop(0), "importance": 70, "signals": []}), {}

    async def capability() -> str:
        return "chat:fast"

    monkeypatch.setattr(triage_calls, "chat_async", chat)
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", capability)
    return prompts, answers


def test_voice_note_makes_the_window_a_hint_and_names_both_sides():
    assert "определяет только содержание разговора" in _VOICE_NOTE
    assert "лишь подсказка" in _VOICE_NOTE
    itstep, other = _VOICE_NOTE.split("Личные системы Димы")
    assert "Sintegrum/SintOS" in itstep and "Офис и Пульт" in other
    assert "проект неясен — other" in other


def test_voice_note_separates_the_two_academies():
    itstep, finance = _VOICE_NOTE.split("«Академия финансовой грамотности»")
    assert "академии IT STEP (филиал в Джакарте" in itstep
    assert "даже если название IT STEP не прозвучало" in itstep
    assert "academy.zapleo.com" in finance and "other, не itstep" in finance
    assert "Одно слово «академия» ещё не означает itstep" in finance


def test_note_precedes_the_event_and_only_for_voice():
    system, user = build_single_prompt(_event(1, PULT, WORK_WINDOW))
    assert system["content"].endswith(_VOICE_NOTE) and PULT not in system["content"]
    assert user["content"].index(PULT) < user["content"].index(WORK_WINDOW)
    letter = _event(1, PULT, WORK_WINDOW, source="gmail")
    system, user = build_single_prompt(letter)
    assert system == {"role": "system", "content": TRIAGE_PROMPT_TEMPLATE}
    data = json.loads(user["content"].split("\n", 1)[1].rsplit("\n", 2)[0])
    assert data == {"source": "gmail", "account": "laptop", "occurred_at": "2026-01-01T00:00:00",
                    "content": letter.content_text}


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "second"), [(ACADEMY, PULT), (PULT, ACADEMY)])
async def test_consecutive_conversations_do_not_see_each_other(model, first, second):
    prompts, answers = model
    answers += ["itstep", "other"] if first == ACADEMY else ["other", "itstep"]
    expected = list(answers)
    results = [await triage_calls.triage_one(_event(n, text, PLAIN_WINDOW))
               for n, text in enumerate((first, second), 1)]
    assert [r["project"] for r in results] == expected
    assert len(prompts) == 2
    assert first in prompts[0] and second not in prompts[0]
    assert second in prompts[1] and first not in prompts[1]


@pytest.mark.asyncio
async def test_personal_pult_after_itstep_reaches_the_office_path(model, sqlite_db):
    _, answers = model
    answers += ["itstep", "other"]
    academy = _event(1, ACADEMY, WORK_WINDOW)
    pult = _event(2, PULT + " Проект Vera.", PLAIN_WINDOW)
    academy_row = _inbox_row(academy, await triage_calls.triage_one(academy))
    pult_row = _inbox_row(pult, await triage_calls.triage_one(pult))
    assert work(academy_row, set())
    assert not work(pult_row, set())
    assert (await resolve_project(pult_row)).project == "vera"


@pytest.mark.asyncio
async def test_unclear_conversation_asks_instead_of_naming_a_project(model, sqlite_db):
    _, answers = model
    answers.append("other")
    event = _event(3, UNCLEAR, PLAIN_WINDOW)
    choice = await resolve_project(_inbox_row(event, await triage_calls.triage_one(event)))
    assert (choice.project, choice.reason, choice.question) == (None, "unknown_project", QUESTION)


@pytest.mark.asyncio
async def test_two_academies_take_different_routes(model, sqlite_db):
    _, answers = model
    answers += ["itstep", "other"]
    itstep = _event(5, CYRILLIC_ACADEMY, PLAIN_WINDOW)
    finance = _event(6, FINANCE_ACADEMY, PLAIN_WINDOW)
    itstep_row = _inbox_row(itstep, await triage_calls.triage_one(itstep))
    finance_row = _inbox_row(finance, await triage_calls.triage_one(finance))
    assert work(itstep_row, set())
    assert not work(finance_row, set())
    # Названия финансовой академии маршрут не знает: запись уточняют, а не относят к IT STEP.
    choice = await resolve_project(finance_row)
    assert (choice.project, choice.reason) == (None, "unknown_project")


@pytest.mark.parametrize(("text", "window", "project"), [
    (ACADEMY, PLAIN_WINDOW, "itstep"),
    ("Рабочая планёрка без названия.", PLAIN_WINDOW, "itstep"),
    (ACADEMY, PLAIN_WINDOW, "other"),
    (UNCLEAR, WORK_WINDOW, "other"),
])
def test_itstep_never_enters_the_personal_office(text, window, project):
    assert work(_inbox_row(_event(4, text, window), {"project": project}), set())
