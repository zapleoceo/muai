"""Letters of the bank BIDV: synthetic names, cards, amounts and references only."""
from __future__ import annotations

from datetime import datetime

import pytest
from dashboard.console.finance import bidv, history, sources
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

OWNER = frozenset({"тест", "sample", "owner"})
SENDER = "<care@bidv.com.vn>"
CARD = "BIDV - THÔNG BÁO GIAO DỊCH THẺ THÀNH CÔNG"
DECLINED = "BIDV - THÔNG BÁO GIAO DỊCH THẺ KHÔNG THÀNH CÔNG"
REFUND = "BIDV - THÔNG BÁO HOÀN TRẢ GIAO DỊCH THẺ THÀNH CÔNG"
WITHIN = "Winthin BIDV transfer receipt"
BETWEEN = "Interbank transfer receipt"


def card(amount="12.50 USD", at="03/01/2026 10:20:30", code="A1B2C3", holder="OWNER SAMPLE", number="1111xx2222"):
    return (f"Dear Mr/Ms: {holder} Số thẻ/ Card Number : {number} Chủ thẻ/ Name of cardholder : {holder} "
            f"Giao dịch/ Transaction type : Retail Số tiền giao dịch gốc/ Original amount : {amount} "
            f"Trạng thái giao dịch/ Transaction status : Thành công Vào lúc/ Time : {at} "
            f"Tại/ At : Test Shop Mã giao dịch/ Approval code : {code} Để được hỗ trợ")


def declined():
    return ("your transaction is not successful Số thẻ/ Card Number : 1111xx2222 Chủ thẻ/ Name of cardholder : "
            "OWNER SAMPLE Giao dịch/ Transaction type : Retail Số tiền giao dịch gốc/ Original amount : 12.50 USD "
            "Vào lúc/ Time : 03/01/2026 10:19:00 Tại/ At : Test Shop Trạng thái giao dịch/ Status : Không thành công/ "
            "Unsuccess Lý do/ Reason : Not sufficient funds")


def transfer(holder="OWNER SAMPLE", to="TEST RECIPIENT", number="001ab-CD2", note=""):
    return (f"Dear Valued Customer: {holder} BIDV xin Transaction time: 03/01/2026 10:20:30 Số tham chiếu: "
            f"Reference number: {number} Tài khoản nguồn: Debit account: TEST Số tiền giao dịch: Transaction amount: "
            f"{note} 250,000 VND Phí giao dịch: Transaction fee: Miễn phí Tên người thụ hưởng: Beneficiary name: {to} "
            f"Số tài khoản thụ hưởng: Beneficiary account: TEST Số tiền ghi có: Credit amount: {note} 250,000 VND")


@pytest.fixture
def parse(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')

    def one(body, subject, sender=SENDER, owner=OWNER, at=datetime(2026, 1, 4, 5)):
        found, = sources.extract({"id": 1, "at": at, "account": "fixture", "source": "gmail", "project": "personal",
                                  "triage": {}, "content": body, "meta": {"subject": subject, "from": sender}},
                                 set(), owner)
        return found
    return one


@pytest.mark.parametrize(("body", "subject", "kind", "status"), [
    (card(), CARD, "expense", "receipt"),
    (declined(), DECLINED, "expense", "declined"),
    (card("300,000 VND", code=""), REFUND, "refund", "refund"),
    (transfer(), BETWEEN, "expense", "receipt"),
    (transfer(note="(The actual amount customer enters, not include fee and tax)"), WITHIN, "expense", "receipt"),
    (transfer(to="OWNER SAMPLE"), BETWEEN, "transfer", "transfer"),
])
def test_bank_letter_names_operation_and_owner(parse, body, subject, kind, status):
    row = parse(body, subject)
    assert (row["kind"], row["classification"], row["payer"], row["account_owner"]) == (kind, status, "self", "self")
    assert row["day"] == "2026-01-03"
    assert not row["merchant"]["id"]


@pytest.mark.parametrize("holder", ["OTHER SAMPLE", "SAMPLE", "OWNER SAMPLE OTHER"])
def test_relative_with_the_same_surname_is_not_the_owner(parse, holder):
    assert parse(card(holder=holder), CARD)["account_owner"] == "unknown"
    moved = parse(transfer(holder=holder), BETWEEN)
    assert (moved["kind"], moved["classification"], moved["account_owner"]) == ("unknown", "unverified", "unknown")


def test_unknown_owner_leaves_the_decision_to_a_person(parse):
    assert parse(card(), CARD, owner=frozenset())["payer"] == "unknown"
    assert parse(transfer(), BETWEEN, owner=frozenset())["kind"] == "unknown"


def test_other_sender_cannot_pass_for_the_bank(parse):
    row = parse(card(), CARD, sender="BIDV <care@bidv.com.vn.example>")
    assert (row["account_owner"], row["proof"]) == ("unknown", "")


def test_card_operations_differ_by_code_time_card_and_amount(parse):
    first = parse(card(), CARD)["proof"]
    assert first and first == parse(card(), CARD)["proof"]
    others = [card("13.50 USD"), card(at="03/01/2026 10:20:31"), card(code="A1B2C4"), card(number="1111xx3333")]
    assert len({first, *(parse(body, CARD)["proof"] for body in others)}) == 5
    assert not parse(card(code=""), REFUND)["proof"]


def test_transfer_keeps_the_key_of_already_confirmed_letters(parse):
    assert parse(transfer(), BETWEEN)["proof"] == parse(transfer(), BETWEEN, owner=frozenset())["proof"]


def test_late_letter_does_not_leave_its_month(parse):
    row = parse(card(at="31/12/2025 23:50:00"), CARD, at=datetime(2026, 1, 1, 5))
    assert row["day"] == "2026-01-01"


@pytest.mark.asyncio
async def test_retry_after_a_decline_is_not_a_repeat(sqlite_db, monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')

    async def owner():
        return OWNER
    monkeypatch.setattr(bidv, "owner_words", owner)
    async with get_session() as db:
        for key, body, subject in (("a", declined(), DECLINED), ("b", card(), CARD)):
            db.add(EventRow(source="gmail", account="fixture", source_event_id=key, project="personal",
                            occurred_at=datetime(2026, 1, 3, 5), triage_status="done", content_text=body,
                            metadata_={"subject": subject, "from": SENDER}))
    page = await sources.BudgetAgent.review("2026-01")
    assert {i["classification"]: i["possible_duplicate"] for i in page["items"]} == {"declined": False, "receipt": False}
    reasons = sorted(r["reason"] for r in (await history.history_preview("2026-01"))["items"])
    assert reasons == ["Операция отклонена", "Получатель не установлен или виден только посредник"]


@pytest.mark.asyncio
async def test_owner_name_comes_from_the_people_graph(sqlite_db):
    assert await bidv.owner_words() == frozenset()
