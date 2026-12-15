"""Чистые правила обычных писем: что не трогаем без модели и куда ведёт ответ модели."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

CONFIDENT = 0.7
_AUTOMATED = re.compile(
    r"(no-?reply|do-?not-?reply|notifications?@|mailer-daemon|postmaster@|newsletter|"
    r"bounce|alerts?@|digest@|marketing@|news@|info@)", re.I)


@dataclass(frozen=True)
class Verdict:
    """Структурный ответ модели; письмо — данные, ответ — только эти поля."""
    is_task: bool
    project: str | None
    role: str
    confidence: float
    title: str
    reason: str


def prefilter(meta: dict[str, Any] | None, account: str | None,
              accounts: frozenset[str]) -> str | None:
    """None — письмо идёт к модели; иначе причина, почему его не разбираем."""
    m = meta or {}
    if (account or "").lower() not in accounts:
        return "not_personal"
    if str(m.get("direction") or "received") != "received":
        return "own_mail"
    if _AUTOMATED.search(str(m.get("from") or "")):
        return "automated"
    if not str(m.get("subject") or "").strip() and not str(m.get("from") or "").strip():
        return "empty"
    return None


def route(v: Verdict, projects: set[str], candidates: frozenset[str]) -> str:
    """ignore — не задача; assign — единственный исполнитель; owner — решает владелец."""
    if not v.is_task and v.confidence >= CONFIDENT:
        return "ignore"
    if (v.is_task and v.confidence >= CONFIDENT and v.project in projects
            and len(candidates) == 1):
        return "assign"
    return "owner"


def owner_question(meta: dict[str, Any] | None, v: Verdict) -> str:
    m = meta or {}
    guess = f"похоже на задачу проекта {v.project}" if v.is_task and v.project else \
        "непонятно, задача ли это"
    return (f"Письмо от {str(m.get('from') or '?')[:120]} «{str(m.get('subject') or '')[:160]}»: "
            f"{guess} (уверенность {v.confidence:.0%}). Это задача? Какой проект и кому?")[:1000]
