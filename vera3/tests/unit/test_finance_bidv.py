"""Letters of the bank BIDV: synthetic names, cards, amounts and references only."""
from __future__ import annotations

from datetime import datetime

import pytest
from console_kit import client, console_app
from dashboard.console.finance import (
    bidv,
    budget_agent,
    history,
    letter_extract,
    letter_read,
)
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

BASE = "/console/api/finance"
SENDER = "<care@bidv.com.vn>"
CARD = "BIDV - THÔNG BÁO GIAO DỊCH THẺ THÀNH CÔNG"
DECLINED = "BIDV - THÔNG BÁO GIAO DỊCH THẺ KHÔNG THÀNH CÔNG"
REFUND = "BIDV - THÔNG BÁO HOÀN TRẢ GIAO DỊCH THẺ THÀNH CÔNG"
WITHIN = "Winthin BIDV transfer receipt"
BETWEEN = "Interbank transfer receipt"
NOON = "03/01/2026 10:20:30"
OWN = frozenset(bidv.fingerprint("fixture", number) for number in ("1111xx2222", "MINE1", "MINE2"))


def card(amount="250,000 VND", at=NOON, code="A1B2C3", number="1111xx2222"):
    return (f"Dear Mr/Ms: OWNER SAMPLE Số thẻ/ Card Number : {number} Chủ thẻ/ Name of cardholder : OWNER SAMPLE "
            f"Giao dịch/ Transaction type : Retail Số tiền giao dịch gốc/ Original amount : {amount} "
            f"Trạng thái giao dịch/ Transaction status : Thành công/ Successfully Vào lúc/ Time : {at} "
            f"Tại/ At : Test Shop Mã giao dịch/ Approval code : {code} Để được hỗ trợ")


def refusal(at=NOON):
    return ("your transaction is not successful Số thẻ/ Card Number : 1111xx2222 Chủ thẻ/ Name of cardholder : "
            f"OWNER SAMPLE Giao dịch/ Transaction type : Retail Số tiền giao dịch gốc/ Original amount : 250,000 VND "
            f"Vào lúc/ Time : {at} Tại/ At : Test Shop Trạng thái giao dịch/ Status : Không thành công/ "
            "Unsuccess Lý do/ Reason : Not sufficient funds")


def transfer(to="TEST RECIPIENT", number="001ab-CD2", note="", fee="Miễn phí", at=NOON, source="TEST", target="TEST"):
    return (f"Dear Valued Customer: OWNER SAMPLE BIDV xin Transaction time: {at} Số tham chiếu: "
            f"Reference number: {number} Tài khoản nguồn: Debit account: {source} Số tiền giao dịch: Transaction amount: "
            f"{note} 250,000 VND Phí giao dịch: Transaction fee: {fee} Tên người thụ hưởng: Beneficiary name: {to} "
            f"Số tài khoản thụ hưởng: Beneficiary account: {target} Số tiền ghi có: Credit amount: {note} 250,000 VND")


@pytest.fixture(autouse=True)
def _allowed(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')


def parse(body, subject, sender=SENDER, at=datetime(2026, 1, 4, 5), own=frozenset()):
    found, = letter_extract.extract({"id": 1, "at": at, "account": "fixture", "source": "gmail", "project": "personal",
                              "triage": {}, "content": body, "meta": {"subject": subject, "from": sender}}, set(), own)
    return found


async def _letter(key, body, subject, at):
    async with get_session() as db:
        row = EventRow(source="gmail", account="fixture", source_event_id=key, project="personal", occurred_at=at,
                       triage_status="done", content_text=body, metadata_={"subject": subject, "from": SENDER})
        db.add(row)
        await db.flush()
        return row.id


@pytest.mark.parametrize(("body", "subject", "kind", "status"), [
    (card(), CARD, "expense", "receipt"),
    (refusal(), DECLINED, "expense", "declined"),
    (card(code=""), REFUND, "refund", "refund"),
    (card().replace("Retail", "ATM withdrawal"), CARD, "transfer", "transfer"),
    (transfer(), BETWEEN, "expense", "receipt"),
    (transfer(number=""), BETWEEN, "unknown", "unverified"),
    (transfer(note="(The actual amount customer enters, not include fee and tax)"), WITHIN, "expense", "receipt"),
    (transfer(to="OWNER SAMPLE"), BETWEEN, "expense", "receipt"),
])
def test_letter_names_operation_but_never_the_owner(body, subject, kind, status):
    row = parse(body, subject)
    assert (row["kind"], row["classification"]) == (kind, status)
    assert (row["payer"], row["account_owner"]) == ("unknown", "unknown")
    assert (row["day"], row["amount"]) == ("2026-01-03", "250000")
    assert row["received_at"].startswith("2026-01-04T12:00")
    assert row["merchant"]["name"] and not row["merchant"]["id"]


def test_fee_is_kept_apart_from_the_transfer():
    row = parse(transfer(fee="3,000 VND"), BETWEEN)
    assert (row["amount"], row["fee"]) == ("250000", "3000")
    assert "Комиссия банка отдельно: 3000 VND" in row["reason"]
    assert parse(transfer(), BETWEEN)["fee"] == ""


@pytest.mark.parametrize(("operation", "expected"), [
    ("ATM withdrawal", "transfer"),
    ("ATM withdrawal fee", "expense"),
    ("Retail", "expense"),
])
def test_card_without_vietnamese_label_still_distinguishes_atm_fees(operation, expected):
    body = card().replace("Retail", operation).replace("Số tiền giao dịch gốc/ ", "")
    assert parse(body, CARD)["kind"] == expected


def test_purchase_currency_is_not_the_debited_amount():
    assert "списано со счёта в донгах" in parse(card("12.50 USD"), CARD)["reason"]
    assert "списано" not in parse(card(), CARD)["reason"]


@pytest.mark.parametrize(("body", "subject"), [
    ("New template. Total 250,000 VND", DECLINED),
    ("New template. Total paid 250,000 VND", "BIDV: " + DECLINED + " (2)"),
    ("Payment 250,000 VND was not successful", "Thông báo"),
    (card(), DECLINED),
])
def test_refusal_survives_a_changed_template(body, subject):
    assert parse(body, subject)["classification"] == "declined"


def test_other_sender_cannot_pass_for_the_bank():
    row = parse(card(), CARD, sender="BIDV <care@bidv.com.vn.example>")
    assert (row["proof"], row["day"]) == ("", "2026-01-04")


def test_card_operations_differ_by_code_time_card_and_amount():
    first = parse(card(), CARD)["proof"]
    assert first and first == parse(card(), CARD)["proof"]
    others = [card("260,000 VND"), card(at="03/01/2026 10:20:31"), card(code="A1B2C4"), card(number="1111xx3333")]
    assert len({first, *(parse(body, CARD)["proof"] for body in others)}) == 5
    assert not parse(card(code=""), REFUND)["proof"]


@pytest.mark.parametrize("at", ["", "45/01/2026 10:00:00", "03/01/2025 10:00:00", "20/01/2026 10:00:00"])
def test_unreadable_date_is_shown_as_unconfirmed(at):
    row = parse(card(at=at), CARD)
    assert (row["day"], row["classification"]) == ("2026-01-04", "unverified")
    assert "Дата операции в письме не читается" in row["reason"]


@pytest.mark.asyncio
async def test_late_letter_belongs_to_the_month_of_the_operation(sqlite_db):
    await _letter("late", card(at="31/12/2025 23:50:00"), CARD, datetime(2026, 1, 8, 5))
    await _letter("ahead", card(at="01/01/2026 00:10:00"), CARD, datetime(2025, 12, 31, 16, 30))
    for month, day in (("2025-12", "2025-12-31"), ("2026-01", "2026-01-01")):
        assert [i["day"] for i in (await budget_agent.BudgetAgent.review(month))["items"]] == [day]
        assert [i["day"] for i in (await history.history_preview(month))["items"]] == [day]
    assert not (await budget_agent.BudgetAgent.review("2026-02"))["items"]


@pytest.mark.asyncio
async def test_refusal_cannot_be_posted_and_a_retry_is_not_a_repeat(sqlite_db):
    refused = await _letter("a", refusal(), DECLINED, datetime(2026, 1, 3, 5))
    broken = await _letter("c", "New template. Paid 90,000 VND", DECLINED, datetime(2026, 1, 3, 5))
    await _letter("b", card(), CARD, datetime(2026, 1, 3, 5))
    items = (await budget_agent.BudgetAgent.review("2026-01"))["items"]
    assert sorted((i["classification"], i["possible_duplicate"]) for i in items) == [
        ("declined", False), ("declined", False), ("receipt", False)]
    async with client(console_app()) as web:
        for ident, amount in ((refused, "250000"), (broken, "90000")):
            answer = await web.post(f"{BASE}/evt-{ident}-0", json={
                "rev": 0, "kind": "expense", "amount": amount, "currency": "VND", "day": "2026-01-03",
                "title": "Проба", "payer": "self", "account_owner": "self"})
            assert answer.status_code == 422, answer.text


@pytest.mark.parametrize(("body", "subject", "kind", "party"), [
    (card(), CARD, "expense", "self"),
    (card(number="1111xx3333"), CARD, "expense", "unknown"),
    (transfer(source="MINE1", target="MINE2"), WITHIN, "transfer", "self"),
    (transfer(source="MINE1", target="OUTSIDE"), BETWEEN, "expense", "self"),
    (transfer(source="MINE1", target="OUTSIDE", to="OWNER SAMPLE"), BETWEEN, "expense", "self"),
    (transfer(source="MINE1").replace("Beneficiary account", "Recipient"), BETWEEN, "expense", "self"),
    (transfer(source="MINE1", target="").replace("Beneficiary account: ", "Beneficiary account:"), BETWEEN, "expense", "self"),
    (transfer(source="OUTSIDE", target="MINE1"), BETWEEN, "expense", "unknown"),
    (transfer(source="").replace("Debit account: ", "Debit account - "), BETWEEN, "expense", "unknown"),
])
def test_only_confirmed_numbers_prove_ownership(body, subject, kind, party):
    row = parse(body, subject, own=OWN)
    assert (row["kind"], row["payer"], row["account_owner"]) == (kind, party, party)
    assert row["classification"] == ("transfer" if kind == "transfer" else "receipt")


def test_same_mask_in_another_mailbox_is_another_card():
    assert bidv.fingerprint("fixture", "1111xx2222") != bidv.fingerprint("other", "1111xx2222")
    assert bidv.fingerprint("fixture", " ") == ""


def test_words_of_refusal_in_the_text_do_not_hide_a_payment():
    item = parse("Total paid 250,000 VND\nNếu giao dịch không thành công, vui lòng liên hệ", "BIDV: notice")
    assert item["classification"] == "unverified" and item["needs_review"] and "отказе" in item["reason"]


def test_refusal_on_an_own_card_stays_declined():
    assert parse(refusal(), DECLINED, own=OWN)["classification"] == "declined"


@pytest.mark.parametrize("target", ["OUTSIDE", "MINE2"])
def test_confirming_an_account_keeps_the_key_of_posted_letters(target):
    body = transfer(source="MINE1", target=target)
    assert parse(body, BETWEEN)["proof"] == parse(body, BETWEEN, own=OWN)["proof"] != ""


async def _post(ident, **fields):
    async with client(console_app()) as web:
        path = f"{BASE}/evt-{ident}-0" + ("/undo" if set(fields) == {"rev"} else "")
        body = fields if path.endswith("undo") else {
            "rev": 0, "kind": "expense", "currency": "VND", "day": "2026-01-03", "title": "Проба",
            "payer": "self", "account_owner": "self", **fields}
        return await web.post(path, json=body)


async def _three():
    return [await _letter(code, card(f"{n}0,000 VND", code=code), CARD, datetime(2026, 1, 3, 5))
            for n, code in ((1, "AAAA"), (2, "BBBB"), (3, "CCCC"))]


async def _owner(ident):
    return (await letter_read.proposal(f"evt-{ident}-0"))["account_owner"]


@pytest.mark.asyncio
async def test_confirming_one_operation_makes_the_account_own(sqlite_db):
    first, _, third = await _three()
    assert (await _post(first, amount="10000")).status_code == 200
    assert await _owner(third) == "self"
    owners = {i["account_owner"] for i in (await history.history_preview("2026-01"))["items"]}
    assert owners == {"self"}
    page = await budget_agent.BudgetAgent.review("2026-01")
    assert "account_key" not in str(page) and "1111xx2222" not in str(page)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"account_owner": "other", "payer": "other"}, {"account_owner": "unknown"}, {"archived": True}, None])
async def test_correcting_the_same_record_takes_the_trust_back(sqlite_db, change):
    first, _, third = await _three()
    saved = (await _post(first, amount="10000")).json()
    stale = await _post(first, amount="10000", rev=saved["rev"] + 5, account_owner="other", payer="other")
    assert stale.status_code == 409 and await _owner(third) == "self"
    answer = await _post(first, rev=saved["rev"], **({"amount": "10000", **change} if change else {}))
    assert answer.status_code == 200, answer.text
    assert await _owner(third) == "unknown"


@pytest.mark.asyncio
async def test_undo_leaves_an_independent_confirmation(sqlite_db):
    first, second, third = await _three()
    saved = (await _post(first, amount="10000")).json()
    assert (await _post(second, amount="20000")).status_code == 200
    assert (await _post(first, rev=saved["rev"])).status_code == 200
    assert await _owner(third) == "self"


@pytest.mark.asyncio
async def test_an_account_named_foreign_once_is_not_trusted(sqlite_db):
    first, second, third = await _three()
    await _post(first, amount="10000")
    assert (await _post(second, amount="20000", account_owner="other", payer="other")).status_code == 200
    assert await _owner(third) == "unknown"


def test_a_reversed_card_payment_is_not_a_second_expense():
    paid = parse(card(), CARD)
    back = parse(card(), CARD.replace("GIAO DỊCH", "HỦY GIAO DỊCH", 1))
    assert (back["kind"], back["classification"]) == ("refund", "refund") and back["proof"] != paid["proof"]


@pytest.fixture
def two_mailboxes(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"],["gmail","relative"]]')


def test_bank_confirmed_recipient_belongs_to_one_mailbox_only(two_mailboxes):
    """Счёт, который подтвердил банк, свой только у того пользователя, чьё письмо его назвало."""
    row = {"id": 1, "at": datetime(2026, 1, 4, 5), "source": "gmail", "project": "personal", "triage": {},
           "content": card(), "meta": {"subject": CARD, "from": SENDER}}
    mine, = letter_extract.extract({**row, "account": "fixture"}, set(), OWN)
    other, = letter_extract.extract({**row, "account": "relative"}, set(), OWN)
    assert (mine["payer"], mine["account_owner"]) == ("self", "self")
    assert (other["payer"], other["account_owner"]) == ("unknown", "unknown") and mine["account_key"] != other["account_key"]
