"""Regression cases for currency markers, signed bank messages and ambiguous transfers."""
from datetime import date, datetime

import pytest
from dashboard.console.finance import ledger, letter_extract, letter_fold


@pytest.fixture
def parse(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')

    def proposals(body, subject="", sender=""):
        return letter_extract.extract({"id": 1, "at": datetime(2026, 1, 1), "account": "fixture", "source": "gmail",
                                "project": "personal", "triage": {}, "content": body,
                                "meta": {"subject": subject, "from": sender}}, set())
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


BIDV_SUBJECT = "Interbank transfer receipt"
BIDV_SENDER = "SmartBanking <test@bidv.com.vn>"
BIDV_BODY = (
    "Tài khoản trích nợ / Debit account TEST-DEBIT "
    "Số tiền giao dịch / Transaction amount: 250,000 VND "
    "Phí giao dịch / Transaction fee: 3,000 VND "
    "Số tiền ghi có / Credit amount: 250,000 VND"
)


@pytest.mark.parametrize("body", [
    BIDV_BODY,
    BIDV_BODY.replace("3,000 VND", "Người chuyển trả phí"),
    BIDV_BODY.replace(" / ", "\n").replace("Số tiền", "\nSố tiền"),
])
def test_bilingual_bidv_receipt_has_one_review_candidate_even_with_fee(parse, body):
    rows = parse(body, BIDV_SUBJECT, BIDV_SENDER)
    assert [(r["id"], r["kind"], r["currency"], r["amount"]) for r in rows] == [
        ("evt-1-0", "unknown", "VND", "250000"),
    ]
    assert rows[0]["classification"] == "unverified"


@pytest.mark.parametrize(("body", "subject", "sender"), [
    (BIDV_BODY, BIDV_SUBJECT, "SmartBanking <test@notbidv.com.vn>"),
    (BIDV_BODY, "Monthly statement", BIDV_SENDER),
    (BIDV_BODY.replace("Credit amount: 250,000", "Credit amount: 150,000"), BIDV_SUBJECT, BIDV_SENDER),
    (BIDV_BODY.replace("Debit account", "Other account"), BIDV_SUBJECT, BIDV_SENDER),
    (BIDV_BODY + " Unrelated line: 700 VND", BIDV_SUBJECT, BIDV_SENDER),
])
def test_bidv_receipt_rule_does_not_suppress_uncertain_matches(parse, body, subject, sender):
    assert "income" in {row["kind"] for row in parse(body, subject, sender)}


def test_bidv_reference_not_amount_identifies_repeat(parse):
    first, = parse("Reference number: TEST-001 " + BIDV_BODY, BIDV_SUBJECT, BIDV_SENDER)
    copy, = parse("Reference number: TEST-001 " + BIDV_BODY, BIDV_SUBJECT, BIDV_SENDER)
    other, = parse("Reference number: TEST-002 " + BIDV_BODY, BIDV_SUBJECT, BIDV_SENDER)
    blank, = parse("Reference number: " + BIDV_BODY, BIDV_SUBJECT, BIDV_SENDER)
    assert first["proof"] and first["proof"] == copy["proof"] != other["proof"]
    assert not blank["proof"]

def test_false_currency_does_not_renumber_saved_records(parse):
    rows = parse("Transaction 2026 đến 2027. Списано 30 USD")
    assert [(r["id"], r["kind"]) for r in rows] == [("evt-1-1", "expense")]


def test_unknown_can_be_dismissed_but_not_posted():
    data = {"rev": 0, "kind": "unknown", "day": date(2025, 1, 1), "amount": 10, "currency": "USD", "title": "Сверка"}
    assert ledger.Record(**data, archived=True).archived
    with pytest.raises(ValueError, match="Выберите тип"):
        ledger.Record(**data)


def test_paid_receipt_components_not_independent_movements(parse):
    row, = letter_fold.fold(parse("Subtotal: 10 USD\nTax: 2 USD\nAmount paid: 12 USD", "Payment receipt"), {})
    assert (row["id"], row["amount"], row["kind"]) == ("evt-1-2", "12", "expense")
    assert [o["id"] for o in row["others"]] == ["evt-1-0", "evt-1-1"]
    # An incomplete or multi-payment document cannot be collapsed by amount.
    rows = parse("Amount paid: 12 USD\nAmount paid: 12 USD", "Payment receipt")
    assert [r["id"] for r in rows] == ["evt-1-0", "evt-1-1"]


def test_reply_does_not_recreate_quoted_payment(parse):
    rows = parse("Charged 13 USD\nOn Mon, Example wrote:\n> Charged 12 USD", "Payment receipt")
    assert [(r["id"], r["amount"], r["cited"]) for r in rows] == [("evt-1-0", "13", False), ("evt-1-1", "12", True)]
    rows = parse("> Charged 12 USD\nCharged 15 USD", "Payment receipt")
    assert [(r["id"], r["amount"], r["cited"]) for r in rows] == [("evt-1-0", "12", True), ("evt-1-1", "15", False)]
