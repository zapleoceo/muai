"""Один платёж — одна строка на разборе. Все письма, номера и суммы выдуманы."""
from __future__ import annotations

from datetime import datetime

import pytest
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console.finance import ledger, receipt, sources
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
        assert item["proof"] and len(item["parts"]) > 5
        assert "11112222" not in str(item) and "AB127" not in str(item)
        await write(c, entry(amount="12", account="Карта"), item["id"])
        assert not await _items(c)
        assert (await c.get(URL + MONTH)).json()["summaries"]["USD"]["expense"] == "12"


async def test_invoice_and_receipt_letters_and_a_repeat_are_evidence_of_one_payment(sqlite_db):
    await seed_receipts([
        {"content_text": PDF, "metadata_": {"subject": "Invoice from Shop", "from": SHOP}, "occurred_at": datetime(2026, 1, 1, 2)},
        {"content_text": LETTER, "metadata_": MAIL},
        {"content_text": LETTER, "metadata_": MAIL, "occurred_at": datetime(2026, 1, 9, 2)},
    ])
    async with client(console_app()) as c:
        item, = await _items(c)
        assert item["classification"] == "receipt" and len(item["evidence"]) == 3 and item["day"] == "2026-01-02"
        row, = (await c.get(URL + "/history" + MONTH)).json()["items"]
        assert row["amount"] == "12.00"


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
        assert set(quoted) == {"80", "32", "33"}  # строки со знаком «>» — чистая цитата
        assert all(i["classification"] == "unverified" and i["needs_review"] and "после цитаты" in i["reason"]
                   for i in quoted.values())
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


async def test_repeat_of_an_order_letter_needs_the_same_seller_and_day(sqlite_db):
    await seed_receipts([_paid("Order #1001", 40, 3), {**_paid("Order #1001", 40, 3), "occurred_at": datetime(2026, 1, 8, 5)}])
    async with client(console_app()) as c:
        item, = await _items(c)
        assert len(item["evidence"]) == 2


async def test_two_payments_inside_one_letter_are_not_one(sqlite_db):
    await seed_receipts([{"content_text": "Booking code BK-7001\nPaid: $50.00\nPaid: $50.00", "metadata_": {
        "subject": "Payment confirmation", "from": SHOP}}])
    async with client(console_app()) as c:
        assert len(await _items(c)) == 2


async def test_invoice_after_the_receipt_or_between_two_payments_stays(sqlite_db):
    bill = {"content_text": "Invoice number IN-300 Amount due $300.00", "metadata_": {"subject": "Invoice", "from": SHOP}}
    await seed_receipts([_paid("Invoice number IN-300", 300, 3), {**bill, "occurred_at": datetime(2026, 1, 6, 5)}])
    async with client(console_app()) as c:
        assert sorted(i["classification"] for i in await _items(c)) == ["bill", "receipt"]


async def test_paid_invoice_does_not_come_back_after_posting(sqlite_db):
    bill = {"content_text": "Invoice number IN-300 Amount due $300.00", "metadata_": {"subject": "Invoice", "from": SHOP}}
    await seed_receipts([{**bill, "occurred_at": datetime(2026, 1, 2, 5)}, _paid("Invoice number IN-300", 300, 3)])
    async with client(console_app()) as c:
        item, = await _items(c)
        assert item["classification"] == "receipt"
        await write(c, entry(amount="300", account="Карта"), item["id"])
        assert not await _items(c)
        row, = (await c.get(URL + "/history" + MONTH)).json()["items"]
        assert row["posted"]


@pytest.mark.parametrize(("text", "status"), [
    ("Receipt number 1111-2222 Amount paid $12.00 Payment failed", "declined"),
    ("Payment failed\nReceipt number 1111-2222\nAmount paid $12.00", "unverified"),
    ("Receipt number 1111-2222 Amount paid $12.00 If a payment failed, write us", "unverified"),
    ("Receipt number 1111-2222 Amount paid $12.00 pending", "hold"),
    ("Receipt number 1111-2222 Amount paid $12.00", "receipt")])
async def test_refusal_inside_a_receipt_is_not_an_expense(sqlite_db, text, status):
    await seed_receipts([{"content_text": text, "metadata_": MAIL}])
    async with client(console_app()) as c:
        item, = await _items(c)
        assert item["classification"] == status and item["needs_review"] is (status != "declined")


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
        assert set(items) == {"EUR", "USD"}  # пересчёт в донги — часть той же оплаты
        assert (items["EUR"]["classification"], items["EUR"]["kind"], items["EUR"]["amount"]) == ("bill", "bill", "48.00")


def _read(body, subject="Your receipt"):
    return receipt.read(body, subject, list(MONEY.finditer(body)), set())


async def test_unclear_documents_are_left_to_the_old_reading():
    assert _read("Amount paid $5.00\nAmount paid $6.00") is None
    assert _read("Amount paid $5.00\nAmount paid $5.00") is None  # номера нет: это могут быть две оплаты
    assert _read("Order no. A-100 charged $9.00 Total $5.00") is None
    assert _read(LETTER, "Refund for your receipt") is None
    assert _read("Trial $10.00 Amount paid $0.00").index is None


async def test_saved_copy_of_the_total_answers_for_the_whole_receipt(sqlite_db):
    """До правки владелец мог провести любую из копий итога, а лишние отклонить."""
    await seed_receipts([{"content_text": LETTER, "metadata_": MAIL}])
    async with client(console_app()) as c:
        item, = await _items(c)
        row = {"content": LETTER, "id": int(item["id"].split("-")[1]), "source": "gmail", "account": "fixture",
               "project": "personal", "triage": {}, "at": datetime(2026, 1, 3), "meta": MAIL}
        copy = item["id"].rsplit("-", 1)[0] + "-0"
        assert item["id"] != copy
        assert [r["id"] for r in sources.extract(row, set(), saved={copy: True})] == [copy]
        assert item["id"] in [r["id"] for r in sources.extract(row, set(), saved={copy: False})]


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
        await history.get_by_text("Частей чека", exact=False).wait_for()
        assert await rows.count() == 1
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
