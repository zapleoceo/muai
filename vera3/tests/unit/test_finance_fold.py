"""Разбор ничего не прячет, а сворачивает: каждая сумма письма остаётся строкой или лежит внутри строки."""
from __future__ import annotations

import random
from collections import defaultdict
from datetime import datetime

import pytest
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console.finance import ledger, letter_extract, letter_fold
from test_finance import URL, entry, seed_receipts, write

chromium, served = browser.chromium, browser.served
SHOP = "Shop <pay@shop.example>"
PIECES = [  # строка письма и суммы, которые в ней видны
    ("Receipt number {n}", []), ("Invoice number IN-{n}", []), ("Order #{n}", []), ("Payment code {n}", []),
    ("Date paid January 2, 2026", []), ("Paid on January 5, 2026", []), ("Payment failed yesterday", []),
    ("Amount paid ${a}.00", ["USD"]), ("Paid: ${a}.00", ["USD"]), ("Payment total ${a}.00", ["USD"]), ("Amount due ${a}.00", ["USD"]),
    ("Ticket A. Payment. Total ${a}.00", ["USD"]), ("Charged tax ${a}.00", ["USD"]), ("Purchase: pen ${a}.00", ["USD"]),
    ("${a}.00 paid January 2, 2026", ["USD"]), ("${a}.00 was charged yesterday", ["USD"]), ("you paid {a} EUR", ["EUR"]),
    ("Paid ${a}.00 Visa, paid ${a}.00 Cash", ["USD", "USD"]), ("Refund {a} EUR was credited", ["EUR"]), ("Списано {a} USD", ["USD"]),
    ("Amount paid $0.00", []), ("special offer: get paid {a} EUR", ["EUR"]), ("Payment declined {a} USD", ["USD"]),
]


@pytest.fixture(autouse=True)
def _allowed(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"],["telegram","fixture"]]')


def _row(body, subject="Your receipt", files=(), source="gmail"):
    return defaultdict(lambda: None, id=1, source=source, account="fixture", project="personal", at=datetime(2026, 1, 6, 5),
                       content=body, meta={"subject": subject, "from": SHOP}, extra={"attachments": [{"text": f} for f in files]})


def _text(rnd):
    lines, sums = [], []
    for line, currencies in rnd.choices(PIECES, k=rnd.randint(1, 7)):
        amount = rnd.choice([30, 30, 60, 5])
        lines.append(line.format(n=rnd.choice(["1111-2222", "0001"]), a=amount))
        sums += [(c, amount) for c in currencies]
    return ";\n".join(lines), sums  # без знака между строками «0001» и «$5» читаются как одна сумма


def _reach(rows):
    return {i["id"]: i for r in rows for i in (r, *r["others"])}


@pytest.mark.parametrize("seed", range(6))
def test_every_sum_of_any_letter_stays_reachable(seed):
    rnd = random.Random(seed)
    for _ in range(100):
        body, sums = _text(rnd)
        files = [_text(rnd) for _ in range(rnd.randint(0, 2))]
        letter = _row(body, rnd.choice(["Your receipt", "Invoice", "Payment", "Refund"]), [f for f, _ in files],
                      rnd.choice(["gmail", "gmail", "telegram"]))
        items = letter_extract.extract(letter, set())
        everything = sorted([*sums, *(s for _, more in files for s in more)])
        assert sorted((i["currency"], int(float(i["amount"]))) for i in items) == everything, letter
        rows = letter_fold.fold(items, {})
        assert set(_reach(rows)) == {i["id"] for i in items}, letter
        waiting = {r["id"] for r in rows if r["needs_review"]}
        for item in items:
            posted, rejected = (letter_fold.fold(items, {item["id"]: v}) for v in (True, False))
            assert set(_reach(posted)) == {i["id"] for i in items}, letter
            assert item["id"] in {r["id"] for r in posted}, letter  # проведённая сумма — своя строка
            assert set(_reach(rejected)) == {i["id"] for i in items} - {item["id"]}, letter
            for rest in (posted, rejected):  # решение по одной сумме не снимает с разбора другие явные оплаты
                explicit = {r["id"] for r in rows if not r["lead"] and r["id"] in waiting} - {item["id"]}
                assert explicit <= {r["id"] for r in rest if r["needs_review"]}, letter


@pytest.mark.parametrize("seed", range(6))
def test_every_quoted_payment_of_any_thread_stays_reachable(seed):
    rnd = random.Random(seed)
    for _ in range(60):
        items, expected = [], 0
        for ident in range(1, rnd.randint(2, 5)):
            body, sums = _text(rnd)
            quotes = rnd.choices(["paid 30 USD", "Receipt number 1111-2222; Amount paid $30.00", "Order #7; you paid 60 USD", "price 5 USD"], k=2)
            head = rnd.choice(["On Tue, Jan 6, 2026 at 10:00 AM Me <me@home.example> wrote:", "On Mon, Jan 5, 2026 at 10:00 AM Me wrote:", "Look"])
            letter = _row(f"{body};\n{head}\n> " + "\n> ".join(quotes), "Re: lessons")
            letter["id"] = ident
            letter["at"] = datetime(2026, 1, 4 + ident, 5)
            items += letter_extract.extract(letter, set())
            expected += len(sums) + sum("price" not in q for q in quotes)
        ids = {i["id"] for i in items}
        assert len(items) == len(ids) == expected
        placed = letter_fold.place_quotes(items)
        rows = letter_fold.fold(placed, {})
        assert set(_reach(rows)) == ids
        for item in items:
            for verdict in (True, False):
                rest = letter_fold.fold(placed, {item["id"]: verdict})
                assert set(_reach(rest)) == ids - (set() if verdict else {item["id"]})
                explicit = {r["id"] for r in rows if r["needs_review"] and r["cited"] and not r["others"]} - {item["id"]}
                assert explicit <= {r["id"] for r in rest if r["needs_review"]}


@pytest.mark.parametrize(("body", "rows", "inside"), [
    ("Receipt number 1111-2222\nAmount paid $30.00\nVAT $6.00\n$5.00 was charged yesterday", ["30.00", "5.00"], ["6.00"]),
    ("Receipt number 1111-2222\nAmount paid $30.00\nyou paid 5 EUR", ["30.00", "5"], []),
    ("Amount paid $0.00\nPlan $10.00\n$5.00 was charged", ["5.00"], ["10.00"]),
    ("Total $60.00\nPaid $30.00 Visa, Paid $30.00 Cash", ["60.00", "30.00", "30.00"], []),
    ("Receipt number 1111-2222\nTotal $60.00\nPaid $30.00 Visa, Paid $30.00 Cash", ["60.00", "30.00", "30.00"], []),
    ("Amount paid $30.00\nОплачено картой 5 USD", ["30.00", "5"], []),
    ("Amount paid $30.00\nPaid by Visa $5.00", ["30.00", "5.00"], []),
    ("Amount paid $30.00\nYou paid Ann $5.00", ["30.00", "5.00"], []),
    ("Amount paid $30.00\nПокупка 5 USD", ["30.00", "5"], []),
    ("Ticket A Total $30.00\nTicket B Total $30.00", ["30.00", "30.00"], []),
    ("$30.00 Paid January 2, 2026\nReceipt number 1111-2222\nAmount paid $30.00", ["30.00"], ["30.00"]),
], ids=["yesterday", "other currency", "zero receipt", "two cards", "two cards, numbered", "by card", "by Visa", "to Ann", "purchase", "two tickets", "heading"])
def test_explicit_payments_are_rows_and_the_rest_lies_inside(body, rows, inside):
    items = letter_extract.extract(_row(body), set())
    found = letter_fold.fold(items, {})
    assert sorted(r["amount"] for r in found if r["needs_review"]) == sorted(rows)
    assert sorted({i["amount"] for r in found for i in r["others"]} | {r["amount"] for r in found if not r["needs_review"]}) == inside


def test_after_the_main_sum_is_rejected_only_implicit_sums_need_no_decision():
    items = letter_extract.extract(_row("Receipt number 1111-2222\nPlan $24.00\nVAT $6.00\nAmount paid $30.00\nyou paid 5 EUR"), set())
    main = next(r for r in letter_fold.fold(items, {}) if r["amount"] == "30.00")
    left = letter_fold.fold(items, {main["id"]: False})
    assert [r["amount"] for r in left if r["needs_review"]] == ["5"]
    rest, = (r for r in left if not r["needs_review"])
    assert rest["classification"] == "offer" and [rest["amount"], *(o["amount"] for o in rest["others"])] == ["24.00", "6.00"]


RECEIPT = "Receipt number 1111-2222\nPaid January 31, 2026\nVAT $6.00\nAmount paid $30.00"
META = {"subject": "Your receipt", "from": SHOP, "payer": "self", "account_owner": "self"}


@pytest.mark.parametrize("letter", [
    {"content_text": RECEIPT, "metadata_": META},
    {"content_text": "Files attached", "metadata_": {**META, "subject": "Documents"}, "content_extra": {"attachments": [{"text": RECEIPT}]}},
    {"content_text": "Чек\n" + RECEIPT, "source": "telegram"},
], ids=["letter", "attachment", "telegram"])
@pytest.mark.asyncio
async def test_letter_of_the_next_month_is_seen_in_exactly_one_month(sqlite_db, letter):
    await seed_receipts([{**letter, "occurred_at": datetime(2026, 2, 1, 5)}])
    async with client(console_app()) as c:
        async def read(path, month):
            return (await c.get(f"{URL}/{path}?month={month}")).json()

        item, = (await read("suggestions", "2026-01"))["items"]
        assert item["day"] == "2026-01-31" and [o["amount"] for o in item["others"]] == ["6.00"]
        assert not (await read("suggestions", "2026-02"))["items"] and not (await read("history", "2026-02"))["items"]
        # Владелец отнёс оплату к февралю: остальные суммы видны под ней и там, где она теперь стоит.
        await write(c, entry(amount="30", day="2026-02-01", account="Карта"), item["id"])
        assert not (await read("suggestions", "2026-01"))["items"]
        page = await read("suggestions", "2026-02")
        assert not page["items"] and [o["amount"] for o in page["attached"][item["id"]]["others"]] == ["6.00"]
        row, = (await read("history", "2026-02"))["items"]
        assert row["posted"] and [o["amount"] for o in row["others"]] == ["6.00"]


@pytest.mark.parametrize("width", [375, 1280])
@pytest.mark.asyncio
async def test_nested_sums_open_as_separate_operations(served, chromium, width):
    today = ledger.today()
    text = (f"$30.00 Paid {today:%B} {today.day}, {today.year}\nReceipt number 1111-2222\nPlan $24.00\nVAT $6.00\n"
            "Amount paid $30.00\nyou paid 5 EUR")
    seen = {"metadata_": META, "occurred_at": datetime(today.year, today.month, today.day, 3)}
    await seed_receipts([{"content_text": text, **seen}, {"content_text": "Receipt\nVAT $7.00\nAmount paid $70.00", **seen}])
    async with client(console_app()) as c:
        await write(c, entry(amount="70", day=today.isoformat(), account="Карта"), "evt-2-1")
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        history = view.get_by_role("region", name="История транзакций")
        async def unfold():
            await history.locator(".fin-more > summary").first.wait_for()
            await page.wait_for_load_state("networkidle")  # догрузка перерисовывает список
            for summary in await history.locator(".fin-more > summary").all():
                await summary.click()

        await unfold()
        await history.get_by_text("Другие суммы в письме · 1", exact=True).wait_for()  # в подробностях проведённой операции
        await view.get_by_role("button", name="На разбор", exact=True).click()
        await history.get_by_text("Требует подтверждения", exact=False).first.wait_for()
        assert await history.locator(".fin-entry").count() == 2
        await unfold()
        others = history.get_by_text("Другие суммы в письме · 2", exact=True)
        await others.wait_for()
        assert await history.get_by_text("Копии · 1", exact=True).count() == 1
        await browser.shot(page, f"synthetic-finance-nested-closed-{width}")
        await others.click()
        await browser.shot(page, f"synthetic-finance-nested-open-{width}")
        assert await browser.no_sideways_scroll(page)
        await history.get_by_role("button", name="Отдельной операцией · 6 USD").click()
        await view.get_by_text("Сверить первоисточник", exact=True).wait_for()
        assert await view.locator("input").evaluate_all("els=>els.some(e=>parseFloat(e.value)===6)")
        assert not errors
    finally:
        await page.context.close()
