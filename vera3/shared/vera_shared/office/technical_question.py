"""Existing read-only routes can be taken up by a curator without an owner decision."""
from __future__ import annotations

import re

from vera_shared.office.pm_consent import names_owner_matter, owner_decides

_ROUTE = re.compile(r"канал|маршрут|оператор|\bchannel\b|\broute\b|\boperator\b", re.I)
_EXISTING = re.compile(r"read.only|только чтени|существующ|действующ|existing|already authorized", re.I)
_PROTECTED = re.compile(
    r"нов\w* доступ|нов\w* прав|расшир\w* (?:scope|прав|доступ)|\bnew access\b|"
    r"\bscopes?\b|оплат|плат[её]ж|бюджет|деньг|\bmoney\b|\bpay(?:ment)?\b|\bbudget\b|"
    r"необратим|irrevers|\bgrant\b|\brevoke\b", re.I)
_ACCEPTED = re.compile(
    r"(?:канал|маршрут|техническ\w* вопрос).{0,60}(?:реш[её]н|найден|принят)|"
    r"(?:беру|принял|продолжаю|веду).{0,60}(?:наблюдени|замер|проверку)|"
    r"technical channel resolved|retains.{0,30}monitoring|\baccepted.{0,40}(?:route|monitoring)", re.I)
_NEGATIVE = re.compile(r"не (?:принял|беру|веду)|не реш[её]н|not (?:resolved|accepted)", re.I)


def protected_decision(question: str) -> bool:
    return bool(_PROTECTED.search(question) or names_owner_matter(question)
                or owner_decides(question, None, None))


def technical_route(question: str) -> bool:
    """Only a route to an existing resource, never a request to change authority."""
    return bool(_ROUTE.search(question) and _EXISTING.search(question)
                and not protected_decision(question))


def accepted_route(text: str) -> bool:
    """A receipt that somebody took the monitoring; a discussion alone is insufficient."""
    return bool(_ACCEPTED.search(text) and not _NEGATIVE.search(text))
