"""Сверка события с транзакцией по тексту: сумма, валюта, дата, контрагент. Без базы."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from vera_shared.ingest.envelope import message_body
from vera_shared.money.amounts import MASK, MONEY, parse_money
from vera_shared.redact_view import redact_view

from brain_search.context.models import Candidate, Match, TransactionQuery
from brain_search.context.tx_repo import GROUP_SEP, Row, integer_pattern

EXCERPT_RADIUS = 120
CENT = Decimal("0.01")
#: Слова из выписки банка, которые ничего не говорят о контрагенте.
_NOISE = frozenset({"payment", "transfer", "card", "purchase", "online", "visa", "mastercard",
                    "ltd", "llc", "inc", "company", "перевод", "оплата", "покупка", "карта"})
_WEIGHTS = {"amount": 0.55, "date": 0.25, "counterparty": 0.2}
_AMOUNT_SCORE = {"exact": 1.0, "amount": 0.6}


@dataclass(frozen=True)
class Hit:
    kind: str
    start: int
    end: int


def _bare_number(amount: Decimal) -> re.Pattern[str]:
    """То же число без валюты, но не кусок большего: не «1 500» при сумме 500."""
    return re.compile(rf"(?<![0-9.,])(?<![0-9]{GROUP_SEP}){integer_pattern(amount)}"
                      rf"(?:[.,][0-9]{{1,2}})?(?![0-9]|{GROUP_SEP}[0-9]{{3}})")


def find_amount(body: str, amount: Decimal, currency: str) -> Hit | None:
    """Лучшее совпадение суммы в тексте: с той же валютой, иначе голое число."""
    loose: Hit | None = None
    for m in MONEY.finditer(body):
        parsed = parse_money(m)
        if parsed is None or abs(parsed[1] - amount) >= CENT:
            continue
        if parsed[0] == currency.upper():
            return Hit("exact", m.start(), m.end())
        loose = loose or Hit("amount", m.start(), m.end())
    if loose:
        return loose
    masked = MONEY.sub(lambda m: " " * len(m.group(0)), body)
    bare = _bare_number(amount).search(masked)
    return Hit("amount", bare.start(), bare.end()) if bare else None


def counterparty_tokens(raw: str | None) -> list[str]:
    words = re.findall(r"[^\W\d_]{3,}", (raw or "").casefold())
    return [w for w in words if w not in _NOISE]


def _excerpt(body: str, hit: Hit) -> str:
    start, end = max(0, hit.start - EXCERPT_RADIUS), hit.end + EXCERPT_RADIUS
    piece = " ".join(body[start:end].split())
    return MASK.sub("•••", redact_view(piece))


def _date_score(at: datetime, occurred: datetime, window_days: int) -> float:
    days = abs((occurred - at).total_seconds()) / 86400
    return round(max(0.0, 1 - days / (window_days + 1)), 3)


def score_row(row: Row, q: TransactionQuery, at: datetime, tokens: list[str]) -> Candidate | None:
    body = message_body(row.content_text)
    hit = find_amount(body, q.amount, q.currency)
    if hit is None:
        return None
    haystack = f"{row.author or ''} {row.content_text}".casefold()
    counterparty = bool(tokens) and any(t in haystack for t in tokens)
    date = _date_score(at, row.occurred_at, q.window_days)
    score = (_WEIGHTS["amount"] * _AMOUNT_SCORE[hit.kind] + _WEIGHTS["date"] * date
             + _WEIGHTS["counterparty"] * counterparty)
    return Candidate(event_id=row.id, at=row.occurred_at.isoformat(), source=row.source,
                     match=Match(amount=hit.kind, date=date, counterparty=counterparty),
                     score=round(score, 3), excerpt=_excerpt(body, hit))
