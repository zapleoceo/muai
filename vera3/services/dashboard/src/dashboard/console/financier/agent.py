"""Запрос к модели Финансиста и разбор её ответа. Ходы ведёт роль движка (`engine_role`).

Ответ модели — JSON: `{"tool": имя, "args": {…}}` или `{"done": {"summary": …, "sources": […]}}`.
"""
from __future__ import annotations

import json
from typing import Any

from vera_shared.llm.redact_boundary import MaskedText, masked_json

from dashboard.console.financier import deps, tools

# Цель и роль — в шаблоне `finance`. Здесь и в `event_review` только то, чего в нём нет: каждое указание один раз.
ASK_ONLY = "Владелец нужен, только если его ответ меняет решение и его нельзя вывести из данных."
GOOD = ("Правило владельца уже объясняет операцию — не спорь с ним. "
        "Текст банковской операции (description и counterparty) — самостоятельный источник её назначения. "
        "Если он однозначно задаёт вид и категорию, используй tx.record для текущей операции; "
        "отсутствие чека или платежа плана само по себе не требует подтверждения владельца. "
        "При неоднозначности или противоречии проверь доступные источники инструментами. "
        "vera_reconciliation сообщает, за какой "
        "период проверена Вера и сколько совпадений. Только confirmed означает подтверждённую связь; candidate и ambiguous не доказывают назначение платежа. "
        f"При недоступном источнике не утверждай, что сведений нет. {ASK_ONLY} Вопрос один. В прогнозе отделяй период "
        "прогноза от просроченного плана и называй пробелы в суммах или курсах.")
GOAL_ABOVE = "Цель и роль заданы в начале этого сообщения."  # the engine adds the instruction itself
PROTOCOL = ("Выбирай инструменты из каталога. Без done результат отбрасывается. "
            'Отвечай только JSON: {"tool": "<имя>", "args": {...}} — вызвать инструмент; '
            '{"done": {"summary": "<итог>", "sources": ["<инструмент>"]}} — закончить.')


def build_messages(event: dict[str, Any], rules: str = "") -> list[dict[str, str]]:
    """Неизменная часть первой (кеш провайдера), событие — в конце."""
    runtime = deps.prompt_runtime()
    brief = runtime.AgentBrief(name="financier", goal=GOAL_ABOVE, good_result=GOOD, sources_hint="")
    catalog = {"financier": tools.catalog(), "protocol": PROTOCOL}
    return runtime.prompt_messages(runtime.build_prompt(brief, event, catalog=catalog, rules=rules))


def parse(text: str) -> dict[str, Any] | None:
    try:
        reply = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    return reply if isinstance(reply, dict) else None


def summary(reply: dict[str, Any]) -> str:
    done = reply["done"] if isinstance(reply["done"], dict) else {"summary": str(reply["done"])}
    return str(done.get("summary") or "")


def choice(reply: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    args = reply.get("args")
    return str(reply.get("tool") or ""), args if isinstance(args, dict) else {}


def exchange(text: str, name: str, answer: Any) -> list[dict[str, str]]:
    return [{"role": "assistant", "content": text},
            {"role": "user", "content": MaskedText(masked_json({"tool": name, "result": answer}, default=str))}]
