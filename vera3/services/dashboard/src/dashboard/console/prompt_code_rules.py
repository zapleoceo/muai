"""Instructions that reach the models from code constants. Shown in the Pult, edited only in the repository."""
from __future__ import annotations

from importlib import import_module
from typing import Any, NamedTuple

from fastapi import Response


class CodeRule(NamedTuple):
    tool: str  # the registry tool whose request carries the text
    name: str
    source: str  # module:constant


CODE_RULES = tuple(CodeRule(*row) for row in (
    ("dispatcher", "Что есть у диспетчера", "server_dispatcher.prompt:HAVE"),
    ("dispatcher", "Формат решения", "server_dispatcher.prompt:GOOD"),
    ("dispatcher", "Когда нужен исполнитель", "server_dispatcher.prompt:OWN"),
    ("dispatcher", "Правила владельца, если поле в Пульте пустое", "server_dispatcher.owner_rules:DEFAULT_RULES"),
    ("dispatcher", "Повторная проверка вопроса", "dashboard.console.inbox.revisits:GUIDE"),
    ("legacy-dispatcher", "Когда нужен исполнитель", "dashboard.console.inbox.dispatch:OWN"),
    ("legacy-dispatcher", "Что считать рабочим контекстом", "dashboard.console.inbox.dispatch:WORK_MEANING"),
    ("triage", "Контекст владельца", "brain_triage.prompts:_TRIAGE_CONTEXT"),
    ("triage", "Правила проекта и вида события", "brain_triage.prompts:_TRIAGE_RULES"),
    ("triage", "Темы", "brain_triage.prompts:_TRIAGE_TOPICS"),
    ("triage", "Записи микрофона", "brain_triage.prompts:_VOICE_NOTE"),
    ("triage-batch", "Контекст владельца", "brain_triage.prompts:_TRIAGE_CONTEXT"),
    ("triage-batch", "Правила проекта и вида события", "brain_triage.prompts:_TRIAGE_RULES"),
    ("triage-batch", "Темы", "brain_triage.prompts:_TRIAGE_TOPICS"),
    ("triage-batch", "Пачка рассылок", "brain_triage.prompts:_BULK_NOTE"),
    ("finance", "Хороший результат", "dashboard.console.financier.agent:GOOD"),
    ("finance", "Формат ответа", "dashboard.console.financier.agent:PROTOCOL"),
    ("finance", "Учитывать ли событие", "dashboard.console.financier.event_review:_PROMPT"),
    ("pm", "Ответ на вопрос исполнителя", "dashboard.console.pm_role:_QUESTION"),
    ("office_executor", "Рабочий каталог", "vera_shared.office.executors.broker_prompt:WORKSPACE_RULES"),
    ("office_executor", "Правила CI", "vera_shared.office.executors.broker_prompt:CI_RULES"),
    ("office_executor", "Карточка после другого исполнителя", "vera_shared.office.executors.broker_prompt:RETAKEN"),
    ("choose-tool", "Чтение из коннектора", "vera_shared.hub.connector_reads:_PROTOCOL"),
    ("studio", "Исполнение обязанности", "dashboard.console.department.decision:_PROTOCOL"),
    ("search", "Запрос на сводку", "brain_search.synthesis:_SUMMARY_NOTE"),
    ("voice-session", "Справочник имён", "gateway.voice_distill:_NAMES"),
))


def _text(source: str) -> str | None:
    module, _, name = source.partition(":")
    try:
        return getattr(import_module(module), name).strip()
    except ModuleNotFoundError:  # the service is not part of the Pult image
        return None


def rule_count(tool: str) -> int:
    return sum(rule.tool == tool for rule in CODE_RULES)


async def code_rules(response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return {"items": [{**rule._asdict(), "text": _text(rule.source)} for rule in CODE_RULES]}
