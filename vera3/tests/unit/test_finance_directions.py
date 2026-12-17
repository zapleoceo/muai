"""Regression cases for currency markers, signed bank messages and ambiguous transfers."""
from datetime import date, datetime

import pytest
from dashboard.console.finance import ledger, sources


@pytest.fixture
def parse(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')

    def proposals(body, subject=""):
        return sources.extract({"id": 1, "at": datetime(2026, 1, 1), "account": "fixture", "source": "gmail",
                                "project": "personal", "triage": {}, "content": body, "meta": {"subject": subject}}, set())
    return proposals


@pytest.mark.parametrize(("body", "subject", "kinds"), [
    ("Transaction -12 USD", "Call +123456789", ["expense"]),
    ("Transaction +USD 20", "Debit card - 2026-12-01", ["income"]),
    ("Transaction 20 USD", "Call +123456789", ["unknown"]),
    ("Credit amount: 20 USD", "Transaction", ["income"]),
    ("Debit amount: 20 USD", "Transaction", ["expense"]),
    ("Ghi có 5.000 VND. Số dư: 8.000 VND", "Giao dịch", ["income"]),
    ("Ghi nợ 5.000 VND 17:02 đến 10:00", "Giao dịch", ["expense"]),
    ("Transaction +15 USD\nTransaction -12 USD", "", ["income", "expense"]),
    ("Списано 20 USD, зачислено 10 USD", "", ["expense", "income"]),
    ("Charged +20 USD", "", ["unknown"]),
    ("Paid +20 USD", "", ["unknown"]),
    ("Payment received -20 USD", "", ["unknown"]),
    ("Списано +20 USD", "", ["unknown"]),
    ("Refund +3 USD", "", ["refund"]),
    ("Payment due 30 USD", "", ["bill"]),
    ("Incoming transfer 100 USD", "", ["income"]),
    ("Outgoing transfer 50 USD", "", ["expense"]),
    ("Debit amount: 20 USD\nCredit amount: 20 USD", "Transfer", ["unknown"]),
    ("Debit amount: 20 USD\nCredit amount: 20 USD", "Transfer between own accounts", ["transfer"]),
    ("Debit amount: 20 USD\nCredit amount: 20 USD", "Monthly statement", ["expense", "income"]),
    ("Debit account: TEST-A\nTransaction amount: 20000 VND\nCredit amount: 20000 VND",
     "Interbank transfer receipt", ["unknown"]),
])
def test_direction_near_each_amount(parse, body, subject, kinds):
    proposals = parse(body, subject)
    assert [p["kind"] for p in proposals] == kinds
    assert all(p["classification"] == "unverified" for p in proposals if p["kind"] == "unknown")


def test_false_currency_does_not_renumber_saved_records(parse):
    rows = parse("Transaction 2026 đến 2027. Списано 30 USD")
    assert [(r["id"], r["kind"]) for r in rows] == [("evt-1-1", "expense")]


def test_unknown_can_be_dismissed_but_not_posted():
    data = {"rev": 0, "kind": "unknown", "day": date(2025, 1, 1), "amount": 10, "currency": "USD", "title": "Сверка"}
    assert ledger.Record(**data, archived=True).archived
    with pytest.raises(ValueError, match="Выберите тип"):
        ledger.Record(**data)
