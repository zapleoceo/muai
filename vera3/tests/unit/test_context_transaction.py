"""POST /context/transaction: сумма в тексте, валюта, дата, контрагент — без базы."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from brain_search.context import tx_context, tx_repo
from brain_search.context.models import TransactionQuery
from brain_search.context.tx_match import counterparty_tokens, find_amount, score_row
from brain_search.context.tx_repo import Row, integer_pattern

AT = datetime(2026, 12, 10, 12, 0)


def q(amount: str = "1500", currency: str = "USD", **kw) -> TransactionQuery:
    return TransactionQuery(amount=Decimal(amount), currency=currency, at=AT, direction="out", **kw)


def row(eid: int, text: str, hours: float = 0, author: str | None = None) -> Row:
    return Row(eid, "telegram", AT + timedelta(hours=hours), f"Date: x\n---\n{text}", author)


@pytest.mark.parametrize(("amount", "pattern"), [("500", "500"), ("1500", "1[.,   ]?500"),
                                                 ("1234567.89", "1[.,   ]?234[.,   ]?567")])
def test_integer_pattern(amount, pattern):
    assert integer_pattern(Decimal(amount)) == pattern


@pytest.mark.parametrize(("text", "kind"), [
    ("Списано $1,500.00 с карты", "exact"),
    ("оплатил 1 500 usd за хостинг", "exact"),
    ("перевёл 1500 Ивану", "amount"),
    ("1500 eur", "amount"),
    ("итого 21500 usd", None),
    ("1,500,000 VND", None),
    ("баланс 11 500", None),
])
def test_find_amount(text, kind):
    hit = find_amount(text, Decimal("1500"), "usd")
    assert (hit.kind if hit else None) == kind


def test_bare_number_is_not_a_part_of_bigger_one():
    assert find_amount("1 500 000 донгов", Decimal("500"), "USD") is None
    assert find_amount("отдал 500 наличными", Decimal("500"), "USD").kind == "amount"


def test_counterparty_tokens_drop_bank_noise():
    assert counterparty_tokens("CARD PURCHASE GRAB*Taxi 1234") == ["grab", "taxi"]
    assert counterparty_tokens(None) == []


def test_score_prefers_exact_close_and_named():
    query = q(counterparty_raw="GRAB taxi")
    tokens = counterparty_tokens(query.counterparty_raw)
    best = score_row(row(1, "Grab: списано $1,500.00"), query, AT, tokens)
    far = score_row(row(2, "перевёл 1500", hours=60), query, AT, tokens)
    assert best.match.amount == "exact" and best.match.counterparty and best.match.date == 1.0
    assert far.match.amount == "amount" and not far.match.counterparty
    assert best.score > far.score
    assert score_row(row(3, "ничего про деньги"), query, AT, tokens) is None


def test_excerpt_masks_card_and_email():
    cand = score_row(row(1, "карта 4111 1111 1111 1111 списано $1500 a@b.co"), q(), AT, [])
    assert "4111" not in cand.excerpt and "a@b.co" not in cand.excerpt
    assert "$1500" in cand.excerpt


@pytest.mark.asyncio
async def test_service_sorts_and_limits(sqlite_db, monkeypatch):
    rows = [row(1, "перевёл 1500"), row(2, "Списано $1,500.00"), row(3, "без суммы")]

    async def fake(_s, amount, start, end):
        assert amount == Decimal("1500") and start < AT < end
        return rows

    monkeypatch.setattr(tx_repo, "rows_with_amount", fake)
    got = await tx_context.transaction_context(q(limit=1))
    assert [c.event_id for c in got.candidates] == [2] and not got.degraded


def test_sql_regex_matches_grouped_forms():
    rx = re.compile(f"(^|[^0-9]){integer_pattern(Decimal('1500'))}([^0-9]|$)")
    assert all(rx.search(t) for t in ("$1,500", "1 500 грн", "1.500", "1500"))
    assert not any(rx.search(t) for t in ("21500", "15000"))
