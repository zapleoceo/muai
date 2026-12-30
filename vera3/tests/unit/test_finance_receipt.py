"""Один платёж — одна строка на разборе. Все письма, номера и суммы выдуманы."""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import datetime

import pytest
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console.finance import ledger, letter_extract, receipt
from dashboard.console.studio_team import state as st
from test_finance import URL, entry, seed_receipts, write
from vera_shared.money.amounts import MONEY

chromium, served = browser.chromium, browser.served
pytestmark = pytest.mark.asyncio
MONTH = "?month=2026-01"
CHANNEL = {"is_channel": True, "chat_type": "channel", "chat_kind": "channel", "direction": "received"}
LETTER = ("Receipt from Shop $12.00 Paid January 2, 2026 Receipt number 1111-2222 Invoice number AB12-7 "
          "Notebook Qty 1 $8.00 Pen Qty 2 $4.00 Discount -$2.00 Subtotal $10.00 VAT (20%) $2.00 Total $12.00 Amount paid $12.00")
PDF = "Invoice\nInvoice number AB127\nSubtotal $10.00\nVAT 20% on $10.00 $2.00\nTotal $12.00\nAmount due $12.00 USD"
SHOP = "Shop <pay@shop.example>"
MAIL = {"subject": "Your receipt from Shop #1111-2222", "from": SHOP}


@pytest.fixture(autouse=True)
def scope(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"],["telegram","fixture"]]')


async def _items(c, month=MONTH):
    return (await c.get(URL + "/suggestions" + month)).json()["items"]


async def test_receipt_with_invoice_tax_and_positions_is_one_payment(sqlite_db):
    await seed_receipts([{"content_text": LETTER + "\n--- attachment: invoice.pdf ---\n" + PDF, "metadata_": MAIL}])
    async with client(console_app()) as c:
        item, = await _items(c)
        assert (item["amount"], item["kind"], item["classification"]) == ("12.00", "expense", "receipt")
        assert item["day"] == "2026-01-02"  # дата оплаты, а не письма
        assert item["proof"] and len(item["others"]) > 8  # налог, позиции, скидка и счёт из вложения лежат внутри строки
        assert "11112222" not in str(item) and "AB127" not in str(item)
        await write(c, entry(amount="12", account="Карта"), item["id"])
        assert not await _items(c)
        assert (await c.get(URL + MONTH)).json()["summaries"]["USD"]["expense"] == "12"


async def test_repeated_receipt_is_evidence_and_a_separate_invoice_is_a_marked_bill(sqlite_db):
    await seed_receipts([
        {"content_text": PDF, "metadata_": {"subject": "Invoice from Shop", "from": SHOP}, "occurred_at": datetime(2026, 1, 1, 2)},
        {"content_text": LETTER, "metadata_": MAIL},
        {"content_text": LETTER, "metadata_": MAIL, "occurred_at": datetime(2026, 1, 9, 2)},
    ])
    async with client(console_app()) as c:
        items = {i["classification"]: i for i in await _items(c)}
        assert set(items) == {"receipt", "bill"} and items["bill"]["possible_duplicate"]
        assert len(items["receipt"]["evidence"]) == 2 and items["receipt"]["day"] == "2026-01-02"
        rows = (await c.get(URL + "/history" + MONTH)).json()["items"]
        assert sorted(r["kind"] for r in rows) == ["bill", "expense"]


async def test_two_payments_of_one_amount_stay_apart(sqlite_db):
    other = LETTER.replace("1111-2222", "1111-3333").replace("AB12-7", "AB12-8")
    await seed_receipts([
        {"content_text": LETTER, "metadata_": MAIL},
        {"content_text": other, "metadata_": {"subject": "Your receipt from Shop #1111-3333"}},
        {"content_text": "Receipt number 1111-4444 Amount paid $7.00\nReceipt number 1111-5555 Amount paid $7.00",
         "metadata_": {"subject": "Your receipts"}},
    ])
    async with client(console_app()) as c:
        items = await _items(c)
        assert sorted(i["amount"] for i in items) == ["12.00", "12.00", "7.00", "7.00"]
        assert len({i["proof"] for i in items if i["amount"] == "12.00"}) == 2


async def test_letter_read_later_belongs_to_the_month_of_the_payment(sqlite_db):
    await seed_receipts([{"content_text": LETTER, "metadata_": MAIL, "occurred_at": datetime(2026, 2, 1, 2)},
                         {"content_text": LETTER.replace("2222", "9999").replace("January 2, 2026", "January 2, 2025"),
                          "metadata_": {"subject": "Your receipt from Shop"}, "occurred_at": datetime(2026, 2, 3, 2)}])
    async with client(console_app()) as c:
        item, = await _items(c)
        assert item["day"] == "2026-01-02"
        old, = await _items(c, "?month=2026-02")
        assert old["classification"] == "unverified" and "02.01.2025" in old["reason"]


async def test_amounts_after_a_quote_stay_visible_but_are_not_dated_expenses(sqlite_db):
    header = "On Mon, Dec 1, 2025 at 10:00 AM Shop wrote:"
    forwarded = "-----Original Message-----\nFrom: Shop\n" + LETTER
    await seed_receipts([
        {"content_text": f"Thank you. {header} price 80 USD. Оплатил 80 USD сегодня", "metadata_": {"subject": "Re: order"}},
        {"content_text": "Спасибо!\n-----Original Message-----\nCharged 32 USD", "metadata_": {"subject": "Re: order"}},
        {"content_text": "Спасибо! 1 дек. 2025 г., 10:00 Магазин пишет: Списано 33 USD", "metadata_": {"subject": "Re: order"}},
        {"content_text": f"Спасибо!\n{header}\n> Charged 34 USD", "metadata_": {"subject": "Re: order"}},
        {"content_text": forwarded, "metadata_": {"subject": "Fwd: Your receipt from Shop"}},
    ])
    async with client(console_app()) as c:
        items = await _items(c)
        quoted = {i["amount"]: i for i in items if i["amount"] != "12.00"}
        assert set(quoted) == {"80", "32", "33", "34"}
        assert all(i["classification"] == "unverified" and i["needs_review"]
                   and ("Из цитаты" if k == "34" else "после цитаты") in i["reason"] for k, i in quoted.items())
        own, = (i for i in items if i["amount"] == "12.00")  # пересланный чек сам называет дату оплаты
        assert (own["classification"], own["day"]) == ("receipt", "2026-01-02")


def _paid(number, amount, day, shop=SHOP, subject="Payment confirmation"):
    return {"content_text": f"{number} Paid January {day}, 2026 Amount paid ${amount}.00",
            "metadata_": {"subject": subject, "from": shop, "payer": "self", "account_owner": "self"},
            "occurred_at": datetime(2026, 1, day, 5)}


@pytest.mark.parametrize("letters", [
    [_paid("Booking code BK-7001", 50, 3), _paid("Booking code BK-7001", 50, 9)],  # предоплата и остаток
    [_paid("Invoice number IN-300", 300, 3), _paid("Invoice number IN-300", 300, 10)],  # два взноса
    [_paid("Order #1001", 40, 3), _paid("Order #1001", 40, 3, "Other <pay@other.example>")],  # два магазина
    [_paid("Order #1001", 40, 3, ""), _paid("Order #1001", 40, 3, "")],  # продавец неизвестен
    [_paid("Receipt number 0001", 40, 3), _paid("Receipt number 0001", 40, 4)],  # касса нумерует каждый день заново
], ids=["booking", "invoice", "shops", "no seller", "daily receipt"])
async def test_order_or_invoice_number_does_not_swallow_the_second_payment(sqlite_db, letters):
    await seed_receipts(letters)
    async with client(console_app()) as c:
        first, second = await _items(c)
        assert [first["possible_duplicate"], second["possible_duplicate"]] == [False, True]
        month = (await c.get(URL + "/history" + MONTH)).json()["items"]
        assert len(month) == 2 and all("повтор" in r["reason"] for r in month)
        amount = first["amount"].split(".")[0]
        await write(c, entry(amount=amount, day=first["day"], account="Карта"), first["id"])
        left, = await _items(c)  # после проведения первой вторая остаётся на разборе и в истории
        assert left["id"] == second["id"] and left["possible_duplicate"]
        rows = {r["id"]: r for r in (await c.get(URL + "/history" + MONTH)).json()["items"]}
        assert rows[second["id"]]["confirmation_required"] and rows[first["id"]]["posted"]
        await write(c, entry(amount=amount, day=second["day"], account="Карта", separate=True), second["id"])
        assert (await c.get(URL + MONTH)).json()["summaries"]["USD"]["expense"] == str(2 * int(amount))


def _rows(monkeypatch, text, subject="Notice"):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    row = defaultdict(lambda: None, id=1, source="gmail", account="fixture", project="personal", at=datetime(2026, 1, 3, 5),
                      content=text, meta={"subject": subject, "from": SHOP})
    return letter_extract.extract(row, set())


def _letter(text, day=3, subject="Payment confirmation", shop=SHOP, **meta):
    return {"content_text": text, "metadata_": {"subject": subject, "from": shop, "payer": "self", "account_owner": "self", **meta},
            "occurred_at": datetime(2026, 1, day, 5)}


NOTE, NUMBER = {"subject": "Notice"}, "PAY12345678"
INVOICE = "Invoice number IN-300 Paid January 3, 2026 Amount paid $30.00 "
REAL = {
    "two instalments of one invoice in one day": (2, [_letter(INVOICE + "installment 1 of 2"), _letter(INVOICE + "2 of 2")]),
    "one order paid twice in one day": (2, [_paid("Order #1001", 30, 3), _paid("Order #1001", 30, 3)]),
    "one booking on two days": (2, [_paid("Booking code BK-7001", 30, 3), _paid("Booking code BK-7001", 30, 9)]),
    "short receipt number without a day": (2, [_letter("Receipt number 0001 Amount paid $30.00", 3),
                                               _letter("Receipt number 0001 Amount paid $30.00", 4)]),
    "short receipt number on two days": (2, [_paid("Receipt number 0001", 30, 3), _paid("Receipt number 0001", 30, 4)]),
    "short receipt number of two shops": (2, [_paid("Receipt number 0001", 30, 3),
                                              _paid("Receipt number 0001", 30, 3, "Other <pay@other.example>")]),
    "short receipt number, unknown shop": (2, [_paid("Receipt number 0001", 30, 3, ""), _paid("Receipt number 0001", 30, 3, "")]),
    "short payment number of two shops": (2, [_letter("Charged 30 USD payment #1001", **NOTE),
                                              _letter("Charged 30 USD payment #1001", **NOTE, shop="Other <pay@other.example>")]),
    "short payment number on two days": (2, [_letter("Charged 30 USD payment #1001", 3, **NOTE),
                                             _letter("Charged 30 USD payment #1001", 4, **NOTE)]),
    "short payment number, unknown shop": (2, [_letter("Charged 30 USD payment #1001", **NOTE, shop=""),
                                               _letter("Charged 30 USD payment #1001", **NOTE, shop="")]),
    "number of the neighbour amount": (2, [_letter("Charged 30 USD transaction ID OP-12345678, charged 30 USD", **NOTE)]),
    "two parts under one order, the second lies inside the first": (1, [_letter("Order #1001\nПредоплата\nИтого: $30.00\nОстаток оплаты\nИтого: $30.00")]),
    "total repeated in one order letter": (1, [_letter("Order #1001\nTotal: $30.00\nThank you\nTotal: $30.00")]),
    "two receipt numbers": (2, [_paid("Receipt number 1111-2222", 30, 3), _paid("Receipt number 1111-3333", 30, 3)]),
    "two paid lines of one booking": (2, [_letter("Booking code BK-7001\nPaid: $30.00\nPaid: $30.00")]),
    "two instalments in one numbered receipt": (2, [_letter(
        "Receipt number 1111-2222\nInstallment 1 of 2. Amount paid $30.00\nInstallment 2 of 2. Amount paid $30.00")]),
    "one id over two equal charges": (2, [_letter("Charged 30 USD\nCharged 30 USD", **NOTE, transaction_id="OP-12345678")]),
    "two files without numbers": (2, [{**_letter("Files attached"), "content_extra": {"attachments": [
        {"text": "Receipt. Amount paid $30.00"}, {"text": "Receipt. Amount paid $30.00"}]}}]),
    "repeated receipt letter": (1, [_paid("Receipt number 1111-2222", 30, 3), _paid("Receipt number 1111-2222", 30, 3)]),
    "repeated short receipt of one day": (1, [_paid("Receipt number 0001", 30, 3), _paid("Receipt number 0001", 30, 3)]),
    "long payment number of two shops": (2, [_letter(f"Charged 30 USD transaction ID {NUMBER}", **NOTE),
                                             _letter(f"Charged 30 USD transaction ID {NUMBER}", **NOTE, shop="Other <pay@other.example>")]),
    "long number in receipts of two shops": (2, [_letter(f"Receipt. Transaction ID {NUMBER} Amount paid $30.00"),
                                                 _letter(f"Receipt. Transaction ID {NUMBER} Amount paid $30.00",
                                                         shop="Other <pay@other.example>")]),
    "one mailbox with and without a name": (1, [_letter(f"Charged 30 USD transaction ID {NUMBER}", **NOTE, shop=shop)
                                                for shop in (SHOP, "pay@shop.example", "Shop Ltd <PAY@shop.example>")]),
    "forwarded copy under another name": (2, [
        _letter(f"Charged 30 USD transaction ID {NUMBER}", **NOTE),
        _letter(f"Look\nFrom: The Shop <pay@shop.example>\n\nCharged  30 USD transaction ID {NUMBER}\n",
                subject="Fwd: Notice", shop="Me <me@home.example>")]),
    "forged sender inside the text": (2, [
        _letter(f"Your order. Charged 30 USD transaction ID {NUMBER}", **NOTE),
        _letter(f"From: {SHOP}\nCharged 30 USD transaction ID {NUMBER}", subject="Fwd: Notice", shop="Me <me@home.example>")]),
    "two senders inside the text": (2, [
        _letter(f"Charged 30 USD transaction ID {NUMBER}", **NOTE),
        _letter(f"From: {SHOP}\nFrom: Other <pay@other.example>\nCharged 30 USD transaction ID {NUMBER}",
                subject="Fwd: Notice", shop="Me <me@home.example>")]),
    "forwarded twice without the first letter": (2, [
        _letter(f"From: {SHOP}\nCharged 30 USD transaction ID {NUMBER}", subject="Fwd: Notice", shop="Me <me@home.example>")] * 2),
    "one person forwards two shops": (2, [
        _letter(f"From: {shop}\nCharged 30 USD transaction ID {NUMBER}", subject="Fwd: Notice", shop="Me <me@home.example>")
        for shop in (SHOP, "Other <pay@other.example>")]),
    "two shops of one mailbox": (2, [_letter(f"{shop}. Charged 30 USD transaction ID {NUMBER}", **NOTE)
                                     for shop in ("Alpha", "Beta")]),
    "a second payment above a forwarded receipt": (3, [  # копия первой не доказана: лишняя строка, а не потерянная оплата
        _letter(f"Charged 30 USD transaction ID {NUMBER}", **NOTE),
        _letter("Charged 30 USD transaction ID OP-87654321\n-----Original Message-----\n"
                f"Charged 30 USD transaction ID {NUMBER}", subject="Fwd: Notice")]),
    "long receipt number on two days": (2, [_paid("Receipt number 1111-2222", 30, 3), _paid("Receipt number 1111-2222", 30, 4)]),
    "one payment code for two payments": (2, [_letter(f"{n}. Payment code 12345678 Amount paid $30.00") for n in ("One", "Two")]),
    "same letter of one shop": (1, [_letter(f"Charged 30 USD transaction ID {NUMBER}", **NOTE)] * 2),
    "a copy of one shop and another shop": (2, [
        _letter(f"Charged 30 USD transaction ID {NUMBER}", **NOTE, shop=shop)
        for shop in (SHOP, "Other <pay@other.example>", SHOP, "Other <pay@other.example>")]),
    "forwarded without the first sender": (2, [
        _letter(f"Charged 30 USD transaction ID {NUMBER}", **NOTE),
        _letter(f"Charged 30 USD transaction ID {NUMBER}", subject="Fwd: Notice", shop="Me <me@home.example>")]),
    "letter and its forwarded copy": (2, [
        _letter(f"Charged 30 USD transaction ID {NUMBER}", **NOTE),
        _letter(f"From: {SHOP}\nCharged 30 USD transaction ID {NUMBER}", subject="Fwd: Notice", shop="Me <me@home.example>")]),
}


async def _forget_issuer(ident):
    """Проводка, записанная до того, как ключ узнал отправителя: sha256 от голого номера."""
    row = await st.find(ledger.STORE, ident)
    if row["proof"]:
        fields = [NUMBER, row["kind"], row["currency"], "30"]
        row["proof"] = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
        await st.edit(ledger.STORE, ident, row["rev"], {k: v for k, v in row.items() if k not in ("id", "rev")})


@pytest.mark.parametrize("legacy", [False, True], ids=["new key", "old key"])
@pytest.mark.parametrize(("payments", "letters"), REAL.values(), ids=REAL)
async def test_every_payment_is_either_waiting_or_posted(sqlite_db, payments, letters, legacy):
    """Проведение или отклонение одной строки не убирает другую ни из разбора, ни из истории и не возвращает её копию."""
    await seed_receipts(letters)
    async with client(console_app()) as c:
        for done in range(payments + 1):
            waiting = await _items(c)
            history = (await c.get(URL + "/history" + MONTH)).json()["items"]
            assert len(waiting) + done == payments
            assert (len([r for r in history if not r["posted"]]), len([r for r in history if r["posted"]])) == (payments-done, done)
            if waiting:
                await write(c, entry(amount="30", day=waiting[0]["day"], account="Карта", separate=True), waiting[0]["id"])
                if legacy:
                    await _forget_issuer(waiting[0]["id"])
        assert (await c.get(URL + MONTH)).json()["summaries"]["USD"]["expense"] == str(30 * payments)


async def test_rejecting_one_instalment_keeps_the_other_and_the_bill(sqlite_db):
    bill = _letter("Invoice number IN-300 Amount due $30.00", 2, "Invoice")
    await seed_receipts([bill, *REAL["two instalments of one invoice in one day"][1]])
    async with client(console_app()) as c:
        items = await _items(c)
        assert sorted(i["classification"] for i in items) == ["bill", "receipt", "receipt"]
        gone = next(i for i in items if i["classification"] == "receipt")
        await write(c, entry(amount="30", archived=True), gone["id"])
        assert {i["id"] for i in await _items(c)} == {i["id"] for i in items} - {gone["id"]}


@pytest.mark.parametrize(("text", "status"), [
    ("Receipt number 1111-2222 Amount paid $12.00 Payment failed", "unverified"),
    ("Payment failed\nReceipt number 1111-2222\nAmount paid $12.00", "unverified"),
    ("Receipt number 1111-2222 Amount paid $12.00 If a payment failed, write us", "unverified"),
    ("Receipt number 1111-2222 Amount paid $12.00 pending", "hold"),
    ("Receipt number 1111-2222 Amount paid $12.00", "receipt")])
async def test_refusal_inside_a_receipt_is_not_an_expense(sqlite_db, text, status):
    await seed_receipts([{"content_text": text, "metadata_": MAIL}])
    async with client(console_app()) as c:
        item, = await _items(c)
        assert item["classification"] == status and item["needs_review"] is (status != "declined")


@pytest.mark.parametrize("sign", ["special offer", "special price", "starting at 3 months", "will be charged later",
                                  "if you upgrade", "Payment failed yesterday", "declined before", "unsubscribe", "promo code",
                                  "предлагаем скидку", "Отклонён прошлый платёж", "limit"])
@pytest.mark.parametrize("paid", ["You paid 5 USD", "charged your card a total of 5 USD", "5 USD was charged", "Списано: 5 USD",
                                  "Заплатил 5 USD", "Paid with account balance: 5 USD"])
async def test_no_sign_outweighs_an_explicit_payment(monkeypatch, sign, paid):
    item, = _rows(monkeypatch, f"{sign}, thank you. {paid}")
    assert item["needs_review"] and item["classification"] in ("receipt", "unverified")


async def test_offer_beside_a_payment_is_a_receipt_and_a_promise_is_not(monkeypatch):
    item, = _rows(monkeypatch, "special offer for you. You paid 5 USD")
    assert item["classification"] == "receipt" and item["kind"] == "expense"
    for text in ("special offer: you will be charged 5 USD", "special offer: get paid 5 USD", "special offer if you paid 5 USD",
                 "special price, you could have paid 5 USD", "special price 5 USD"):
        assert not any(i["needs_review"] for i in _rows(monkeypatch, text)), text
    assert _rows(monkeypatch, "special offer, вам не списано 5 USD")[0]["classification"] == "offer"


async def test_other_payment_inside_a_receipt_is_not_its_part(monkeypatch):
    rows = _rows(monkeypatch, "Receipt number 1111-2222 Amount paid $12.00\nYesterday you paid $5.00")
    assert [i["amount"] for i in rows if i["needs_review"]] == ["12.00", "5.00"]


async def test_family_group_is_not_a_channel(sqlite_db):
    group = {"is_channel": True, "is_supergroup": True, "chat_type": "channel", "chat_kind": "group", "direction": "received"}
    await seed_receipts([{"source": "telegram", "content_text": text, "metadata_": meta} for text, meta in (
        ("Оплата садика - 41 USD", group), ("За кружок - 42 USD", {**group, "owner_participates": True}),
        ("Заплатила за врача - 43 USD", {**group, "owner_participates": False}),
        ("Диван - 44 USD", {**group, "owner_participates": False}),
        ("Диван - 45 USD", {**group, "is_supergroup": False, "chat_kind": "channel"}))])
    async with client(console_app()) as c:
        assert {i["amount"]: i["needs_review"] for i in await _items(c)} == {
            "41": True, "42": True, "43": True, "44": False, "45": False}


async def test_refusals_offers_and_adverts_are_not_expenses(sqlite_db):
    await seed_receipts([
        {"content_text": "$21.00 payment to Shop was unsuccessful", "metadata_": {"subject": "Payment was unsuccessful"}},
        {"content_text": "Your subscription continues: 22 USD will be charged on March 1"},
        {"content_text": "If you upgrade today, payment is 23 USD"},
        {"content_text": "Продам байк + 24 USD", "source": "telegram", "metadata_": CHANNEL},
        {"content_text": "Списано 25 USD", "source": "telegram", "metadata_": CHANNEL},
        {"content_text": "Списано 26 USD. If you have questions, write us"},
    ])
    async with client(console_app()) as c:
        items = {i["amount"].split(".")[0]: i for i in await _items(c)}
        assert {k: i["classification"] for k, i in items.items()} == {
            "21": "declined", "22": "offer", "23": "offer", "24": "offer", "25": "receipt", "26": "receipt"}
        assert {k for k, i in items.items() if i["needs_review"]} == {"25", "26"}
        rows = {r["amount"].split(".")[0]: r for r in (await c.get(URL + "/history" + MONTH)).json()["items"]}
        assert {k for k, r in rows.items() if r["confirmation_required"]} == {"25", "26"}


async def test_foreign_invoice_without_a_rate_is_not_a_charge(sqlite_db):
    await seed_receipts([
        {"content_text": "Invoice no. EU-501 Hosting €40.00 VAT €8.00 Total €48.00 Amount due €48.00",
         "metadata_": {"subject": "Invoice EU-501", "from": SHOP}},
        {"content_text": LETTER.replace("Amount paid $12.00", "Amount paid $12.00 Charged ₫300,000 using 1 USD = 25,000 VND"),
         "metadata_": MAIL},
    ])
    async with client(console_app()) as c:
        items = {i["currency"]: i for i in await _items(c)}
        assert set(items) == {"EUR", "USD", "VND"}  # «Charged ₫300,000» — явная оплата, она всегда своя строка
        assert (items["EUR"]["classification"], items["EUR"]["kind"], items["EUR"]["amount"]) == ("bill", "bill", "48.00")


def _read(body, subject="Your receipt"):
    return receipt.read(body, subject, list(MONEY.finditer(body)), set())


async def test_unclear_documents_are_left_to_the_old_reading():
    assert _read("Amount paid $5.00\nAmount paid $6.00") is None
    assert _read("Ticket A Total $30.00\nTicket B Total $30.00") is None
    assert _read(LETTER, "Refund for your receipt") is None
    assert _read("Trial $10.00 Amount paid $0.00").index is None


async def test_saved_copy_of_the_total_answers_for_the_whole_receipt(sqlite_db):
    """До правки владелец мог провести любую из копий итога, а лишние отклонить."""
    await seed_receipts([{"content_text": LETTER, "metadata_": MAIL}])
    async with client(console_app()) as c:
        item, = await _items(c)
        copy = item["id"].rsplit("-", 1)[0] + "-0"
        assert copy in {o["id"] for o in item["others"]}
        await write(c, entry(amount="12", archived=True), copy)
        again, = await _items(c)
        assert again["id"] == item["id"] and copy not in {o["id"] for o in again["others"]}
        other = again["others"][0]["id"]
        await write(c, entry(amount=again["others"][0]["amount"], day="2026-01-02", account="Карта", separate=True), other)
        assert [i["id"] for i in await _items(c)] == [item["id"]]  # сумма изнутри строки стала отдельной операцией


@pytest.mark.parametrize("width", [375, 1280])
async def test_review_shows_one_payment_and_keeps_refusals_aside(served, chromium, width):
    today = ledger.today()
    now = datetime(today.year, today.month, today.day, 3)
    await seed_receipts([
        {"content_text": LETTER.replace("January 2, 2026", f"{today:%B} {today.day}, {today.year}"), "metadata_": MAIL, "occurred_at": now},
        {"content_text": "Purchase declined 21 USD", "occurred_at": now},
        {"content_text": "Продам стол + 24 USD", "source": "telegram", "occurred_at": now, "metadata_": CHANNEL},
    ])
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        history = view.get_by_role("region", name="История транзакций")
        rows = history.locator(".fin-entry")
        await history.get_by_text("Отклонено", exact=False).wait_for()
        assert await rows.count() == 2  # объявление в историю не попадает
        await view.get_by_role("button", name="На разбор", exact=True).click()
        await rows.get_by_text("Требует подтверждения", exact=False).wait_for()
        assert await rows.count() == 1
        await rows.locator("summary").first.click()
        await history.get_by_text("Другие суммы в письме", exact=False).wait_for()
        assert "12" in await rows.inner_text()
        await history.get_by_text("Отказы и предложения решения не требуют · 2", exact=False).wait_for()
        await browser.shot(page, f"synthetic-finance-one-payment-{width}")
        await view.get_by_label("Направление", exact=True).select_option("settled")
        await history.get_by_text("Предложение или условие", exact=False).wait_for()
        assert await rows.count() == 2
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


async def test_copy_of_an_old_posting_cannot_be_posted_again(sqlite_db):
    text = f"Charged 30 USD transaction ID {NUMBER}"
    await seed_receipts([_letter(text, **NOTE), _letter(text, **NOTE), _letter(text, **NOTE, shop="Other <pay@other.example>")])
    async with client(console_app()) as c:
        record = entry(amount="30", day="2026-01-03", account="Карта", separate=True)
        await write(c, record, "evt-1-0")
        await _forget_issuer("evt-1-0")
        assert [i["id"] for i in await _items(c)] == ["evt-3-0"]
        assert (await c.post(URL + "/evt-2-0", json=record)).status_code == 409
        await write(c, record, "evt-3-0")
        assert not await _items(c)


async def test_rejected_bill_does_not_come_back_from_its_other_copy(sqlite_db):
    await seed_receipts([_letter("Invoice number IN-300\nPlan $30.00\nAmount due $30.00", subject="Invoice")])
    async with client(console_app()) as c:
        item, = await _items(c)
        assert (item["id"], item["classification"]) == ("evt-1-1", "bill")
        body = ledger.Record(**{**entry(amount="30"), "archived": True}).clean()
        await st.edit(ledger.STORE, "evt-1-0", 0, {**body, "proof": ""})
        rest, = await _items(c)
        assert not rest["needs_review"] and rest["leftover"]
