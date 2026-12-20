"""Bounded source excerpts for answer generation and agent search tools."""
from __future__ import annotations

import re
from collections.abc import Sequence

from vera_shared.llm.templates_search import EVIDENCE_RULES as EVIDENCE_RULES
from vera_shared.llm.templates_search import POLARITY_RULES as POLARITY_RULES

from brain_search.identifiers import exact_identifiers
from brain_search.lang import content_words

#: Письмо типичной длины (4-5 тыс. знаков) должно влезать целиком в топ-3.
PRIMARY_CHARS = 8000
SECONDARY_CHARS = 900


#: Room #3920: "PHP 8.5.12 ... fix two critical vulnerabilities" was answered as "affected".


MIN_TERM_LEN = 5
MAX_TERMS = 12
#: Ниже этого бюджета окно не помещается осмысленно: остаётся голова+хвост.
MIN_WINDOW_BUDGET = 300
OMISSION_MARKER = (
    "\n[... middle of stored event omitted: part of the event is not shown "
    "here; verify full event before claiming absence ...]\n")


def excerpt_terms(question: str) -> list[str]:
    """Идентификаторы и характерные слова вопроса: что искать в пропущенной середине.

    Токенайзер и стоп-слова общие с поиском (lang.py), своего не заводим."""
    words = [w for w in content_words(question) if len(w) >= MIN_TERM_LEN]
    return list(dict.fromkeys(exact_identifiers(question) + words))[:MAX_TERMS]


def _first_match(text: str, terms: Sequence[str], lo: int, hi: int) -> int | None:
    """Самая ранняя позиция любого термина в text[lo:hi], без учёта регистра."""
    found = [m.start() for t in terms if t
             for m in [re.compile(re.escape(t), re.IGNORECASE).search(text, lo, hi)] if m]
    return min(found) if found else None


def evidence_excerpt(content: str | None, max_chars: int = PRIMARY_CHARS,
                     terms: Sequence[str] = ()) -> str:
    """Голова и хвост длинного события; середина раскрывается, если там термин запроса.

    Без терминов или без совпадения в пропущенной части результат прежний."""
    text = content or ""
    if len(text) <= max_chars:
        return text
    marker = OMISSION_MARKER
    available = max_chars - len(marker)
    head = available * 2 // 3
    tail = available - head
    pos = _first_match(text, terms, head, len(text) - tail) if terms else None
    if pos is not None and max_chars - 2 * len(marker) >= MIN_WINDOW_BUDGET:
        budget = max_chars - 2 * len(marker)
        head = tail = budget // 3
        window = budget - head - tail
        start = max(head, min(pos - window // 4, len(text) - tail - window))
        return (text[:head] + marker + text[start:start + window] + marker
                + text[-tail:])
    return text[:head] + marker + text[-tail:]
