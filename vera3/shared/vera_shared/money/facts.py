"""Денежные факты из текста события: сумма, валюта, откуда взята, отрывок вокруг.

Чистые функции, без базы. Тот же разбор суммы, что у Финансов и `/context/transaction`
(`vera_shared.money.amounts`), поэтому «что нашла выборка» и «что проверил матчер» не
расходятся. Источник суммы определяется по маркерам, которые дописывают вложения Gmail
(`--- attachment: имя ---`) и media-worker (`--- recognized photo ---`, `--- document ---`).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from vera_shared.ingest.envelope import message_body
from vera_shared.money.amounts import MONEY, parse_money
from vera_shared.redact_view import redact_view

#: Потолок на событие: в выписке на сто строк нужны суммы, а не вся таблица.
MAX_FACTS = 50
EXCERPT_RADIUS = 80

ATTACHMENT_MARK = "--- attachment:"
_MEDIA_MARKS = ("--- recognized photo ---", "--- document ---", "--- recognized image ---")
_MARKS = (ATTACHMENT_MARK, *_MEDIA_MARKS)


@dataclass(frozen=True)
class Fact:
    amount: Decimal
    currency: str
    origin: str  # text | attachment | media
    excerpt: str


def _origin_at(body: str, pos: int, marks: list[tuple[int, str]]) -> str:
    origin = "text"
    for start, kind in marks:
        if start > pos:
            break
        origin = kind
    return origin


def _marks(body: str) -> list[tuple[int, str]]:
    found = []
    for mark in _MARKS:
        kind = "attachment" if mark == ATTACHMENT_MARK else "media"
        for m in re.finditer(re.escape(mark), body):
            found.append((m.start(), kind))
    return sorted(found)


def extract_facts(content_text: str | None) -> list[Fact]:
    """Все суммы с валютой из тела события; одинаковые (сумма, валюта, источник) — одна."""
    body = message_body(content_text)
    marks = _marks(body)
    seen: set[tuple[Decimal, str, str]] = set()
    facts: list[Fact] = []
    for m in MONEY.finditer(body):
        parsed = parse_money(m)
        if parsed is None:
            continue
        currency, amount = parsed
        origin = _origin_at(body, m.start(), marks)
        key = (amount, currency, origin)
        if key in seen:
            continue
        seen.add(key)
        start, end = max(0, m.start() - EXCERPT_RADIUS), m.end() + EXCERPT_RADIUS
        facts.append(Fact(amount.quantize(Decimal("0.01")), currency[:8], origin,
                          redact_view(" ".join(body[start:end].split()))))
        if len(facts) >= MAX_FACTS:
            break
    return facts
