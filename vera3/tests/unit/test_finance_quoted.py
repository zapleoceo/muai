"""Оплата, от которой в почте осталась только цитата."""
from __future__ import annotations

from datetime import datetime

import pytest
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console.finance import ledger, receipt
from dashboard.console.studio_team import state as st
from test_finance import URL, entry, seed_receipts, write

MONTH = "?month=2026-01"
HEADER = "On Mon, Jan 5, 2026 at 10:00 AM Me <me@home.example> wrote:"
QUOTE = f"Thank you!\n{HEADER}\n> I paid 30 USD yesterday"

chromium, served = browser.chromium, browser.served
pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _allowed(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')


def _mail(text, day=8, thread="t1", month=1, **event):
    meta = {"subject": "Re: lessons", "from": "Teacher <t@school.example>", "thread_id": thread, "payer": "self",
            "account_owner": "self", **event.pop("meta", {})}
    return {"content_text": text, "metadata_": meta, "occurred_at": datetime(2026, month, day, 5), **event}


OWN = _mail("I paid 30 USD yesterday", 5, meta={"direction": "sent"})


async def _items(c, month=MONTH):
    return (await c.get(URL + "/suggestions" + month)).json()["items"]


async def _history(c):
    return (await c.get(URL + "/history" + MONTH)).json()["items"]


async def test_only_trace_in_a_quote_is_an_unconfirmed_row(sqlite_db):
    await seed_receipts([OWN, _mail(QUOTE)])
    async with client(console_app()) as c:
        item, = await _items(c)
        assert (item["id"], item["amount"], item["classification"], item["day"]) == ("evt-2-0", "30", "unverified", "2026-01-05")
        assert item["needs_review"] and "Из цитаты" in item["reason"] and item["preview"].startswith("Из цитаты")
        assert not item["proof"] and "cited" not in item
        row, = await _history(c)
        assert row["confirmation_required"] and not row["posted"] and "Из цитаты" in row["reason"]
        assert not (await c.get(URL + MONTH)).json()["items"]  # сама расходом не становится


def _tree(items):
    return {i["id"]: sorted(o["id"] for o in i["others"]) for i in items if i["needs_review"]}


async def _reach(c, book=()):
    """Все суммы, до которых владелец может дойти: строки, их списки и списки под проводками."""
    page = (await c.get(URL + "/suggestions" + MONTH)).json()
    shown = {i["id"] for r in page["items"] for i in (r, *r["others"])}
    under = {i["id"] for r in page["attached"].values() for i in r["others"]} | set(page["attached"])
    history = {i["id"] for r in await _history(c) for i in (r, *r["others"])}
    assert shown | under == history
    return history


async def test_same_quotes_are_one_row_and_different_ones_are_not(sqlite_db):
    deeper, longer = QUOTE.replace("> I paid", "> > I paid"), QUOTE + "\n> yes"
    await seed_receipts([_mail(QUOTE, 8), _mail("Fine\n" + QUOTE, 9), _mail(longer, 10), _mail(QUOTE, 8, "t2"),
                         _mail(QUOTE.replace("Jan 5", "Jan 4"), 11), _mail("Ok\n> I paid 30 USD yesterday", 11), _mail(deeper, 12)])
    async with client(console_app()) as c:
        items = await _items(c)
        assert _tree(items) == {"evt-1-0": ["evt-2-0"], "evt-3-0": [], "evt-4-0": [], "evt-5-0": [], "evt-6-0": [], "evt-7-0": []}
        assert all(i["possible_duplicate"] for i in items if i["id"] != "evt-4-0")
        await write(c, entry(amount="30", day="2026-01-05", account="Карта", separate=True), "evt-1-0")
        assert set(_tree(await _items(c))) == {"evt-3-0", "evt-4-0", "evt-5-0", "evt-6-0", "evt-7-0"}
        assert await _reach(c) == {f"evt-{n}-0" for n in range(1, 8)}


SHOP = {"from": "Shop <pay@shop.example>", "subject": "Your receipt"}
PAID = "Receipt number AAAA-1111\nPaid January 1, 2026\nAmount paid $30.00"


def _cited(text, header="On Fri, Jan 2, 2026 at 10:00 AM Shop <pay@shop.example> wrote:"):
    return f"Thanks\n{header}\n> " + text.replace("\n", "\n> ")


def _shop(text, day=2, **meta):
    return _mail(text, day, meta={**SHOP, **meta})


SAME = _cited(PAID)
A = f"Thanks\n{HEADER.replace('Jan 5', 'Jan 2')}\n> Receipt number AAAA-1111\n> Amount paid $30.00"
B = "Receipt number BBBB-2222\nAmount paid $30.00"


@pytest.mark.parametrize(("other", "quote", "inside"), [
    (_mail(B, 5), A, False),
    (_mail(B, 2), A, False),
    (_mail(B.replace("BBBB-2222", "AAAA-1111"), 5), A, False),
    (_shop(PAID), SAME, True),
    (_shop(PAID), SAME.replace("Paid January 1, 2026", "Paid January 2, 2026"), False),
    (_shop(PAID), SAME.replace("> Paid January 1, 2026\n", ""), False),
    (_shop(PAID.replace("Paid January 1, 2026\n", "")), SAME.replace("> Paid January 1, 2026\n", ""), False),
    (_shop(PAID.replace("January 1, 2026", "1 Jan 10:15")), SAME.replace("January 1, 2026", "1 Jan 10:15"), False),
    (_shop(PAID, subject="Fwd: lessons"), SAME, False),
    (_shop(PAID, **{"from": "Other <pay@other.example>"}), SAME, False),
    (_shop(PAID, **{"from": ""}), SAME, False),
    (_shop(PAID), SAME.replace(" <pay@shop.example>", ""), False),
    (_shop(PAID), SAME.replace("Amount paid", "Visa. Amount paid"), False),
    (_shop(PAID.replace("Receipt number", "Order number")), SAME.replace("Receipt number", "Order number"), False),
    (_mail(B.replace("BBBB-2222", "AAAA-1111"), 2), A, False),
    (_mail("Charged 30 USD", 2), A, False),
    (_mail(B, 5), "Ok\n> paid 30 USD", False),
    (_mail(B, 5), QUOTE, False),
    (_mail(B, 5), "Ok\n> Receipt number BBBB-2222\n> Amount paid $30.00", False),
    (_mail("Invoice number IN-1\nAmount due $30.00", 2, meta={"subject": "Invoice"}), A, False),
    (_mail("Payment 30 USD", 2), A, False),
    (_mail("Payment declined 30 USD", 2), A, False),
    (_shop(PAID.replace("Amount paid", "Refunded")), SAME, False),
    (_shop(PAID), SAME.replace("Amount paid", "Refunded"), False),
    (_mail(A.replace("AAAA", "CCCC"), 7), A, False),
    (_mail(A.replace("Jan 2", "Jan 3"), 7), A, False),
], ids=["other day and number", "other number", "other day", "same payment", "delivered on the quoted day", "quote without a day", "no day at all",
        "day without a year", "forwarded letter", "other sender", "no sender", "quote without a sender", "other text", "order number", "no day, other sender", "same day, one number", "no day and number", "same day, no number", "same number, no day", "bill",
        "unverified", "declined", "refund, quoted payment", "payment, quoted refund", "second quote, number", "second quote, day"])
@pytest.mark.parametrize("target", [0, 1], ids=["original", "quote"])
@pytest.mark.parametrize("archived", [False, True], ids=["posted", "rejected"])
async def test_quote_is_never_dropped(sqlite_db, other, quote, inside, target, archived):
    await seed_receipts([other, _mail(quote, 8)])
    async with client(console_app()) as c:
        items = await _items(c)
        both = {i["id"] for r in items for i in (r, *r["others"])}
        ids = [next(i for i in both if i.startswith(f"evt-{n}-")) for n in (1, 2)]
        assert len(both) == 2 and await _reach(c) == both
        waiting = _tree(items)
        assert (waiting == {ids[0]: [ids[1]]}) if inside else (ids[1] in waiting and not any(waiting.values()))
        if not inside:
            assert next(i for i in items if i["id"] == ids[1])["possible_duplicate"]
        archived |= "declined" in other["content_text"] and not target  # отказ провести нельзя
        await write(c, entry(amount="30", day="2026-01-03", account="Карта", separate=True, archived=archived), ids[target])
        rest = ids[1 - target]
        assert await _reach(c) == ({rest} if archived else both)
        left = _tree(await _items(c))
        assert ids[target] not in left
        assert (rest in left) is (rest in waiting)  # что ждало решения, ждёт и дальше


@pytest.mark.parametrize("target", [1, 2, 3])
@pytest.mark.parametrize("archived", [False, True], ids=["posted", "rejected"])
async def test_quote_does_not_choose_between_two_receipts(sqlite_db, target, archived):
    """Одно и то же стоит в двух письмах одного отправителя: какое из них в цитате, сказать нельзя."""
    await seed_receipts([_shop(PAID), _shop("Copy\n" + PAID), _mail(SAME, 8)])
    async with client(console_app()) as c:
        items = await _items(c)
        assert _tree(items) == {"evt-1-0": [], "evt-2-0": [], "evt-3-0": []}
        assert next(i for i in items if i["id"] == "evt-3-0")["possible_duplicate"]
        gone = f"evt-{target}-0"
        await write(c, entry(amount="30", day="2026-01-02", account="Карта", separate=True, archived=archived), gone)
        assert set(_tree(await _items(c))) == {"evt-1-0", "evt-2-0", "evt-3-0"} - {gone}


@pytest.mark.parametrize(("change", "both", "rows"), [
    (("", ""), True, 1), (("10:00", "11:00"), False, 2), (("Shop <pay@shop.example>", "Ann <ann@home.example>"), False, 2),
    ((", 2026", ""), True, 2), ((" <pay@shop.example>", ""), True, 2), ((" at 10:00 AM", ""), True, 2), (("Jan 2", "Feb 31"), True, 2),
], ids=["same", "other time", "other author", "no year", "no address", "no time", "no such day"])
async def test_same_quotes_need_the_same_header(sqlite_db, change, both, rows):
    await seed_receipts([_mail(SAME.replace(*change, 1), 8) if both else _mail(SAME, 8), _mail(SAME.replace(*change, 1), 9)])
    async with client(console_app()) as c:
        assert len(_tree(await _items(c))) == rows and len(await _reach(c)) == 2


@pytest.mark.parametrize("letters", [1, 2])
async def test_equal_quotes_of_one_letter_are_two_payments(sqlite_db, letters):
    paid = "Look\n" + SAME.split("\n")[1] + "\n> I paid 30 USD\nThat was lunch, and this is dinner:\n> I paid 30 USD"
    await seed_receipts([_mail(paid, 8 + n) for n in range(letters)])
    async with client(console_app()) as c:
        assert [len(copies) for copies in _tree(await _items(c)).values()] == [letters - 1] * 2
        assert len(await _reach(c)) == 2 * letters


async def test_another_sum_in_the_quote_is_another_payment(sqlite_db):
    await seed_receipts([_mail(QUOTE), _mail(f"Ok\n{HEADER}\n> I paid 31 USD\n> The price is 32 USD", 9)])
    async with client(console_app()) as c:
        assert {i["amount"] for i in await _items(c)} == {"30", "31"}  # цена без слова об оплате не показывается


async def test_quote_stays_inside_a_letter_that_came_twice(sqlite_db):
    """Второй экземпляр письма складывается с первым, а цитата есть только в одной из переписок."""
    letter = "Charged 30 USD transaction ID AB123456"
    await seed_receipts([_mail(letter, 5, "t1"), _mail(letter, 5, "t2"), _mail(QUOTE, 8, "t1")])
    async with client(console_app()) as c:
        for archived in (None, False, True):
            if archived is not None:
                row = await st.find(ledger.STORE, "evt-2-0") or {"rev": 0}
                await write(c, entry(amount="30", day="2026-01-05", account="Карта", separate=True, archived=archived, rev=row["rev"]), "evt-2-0")
            assert "evt-3-0" in await _reach(c)


@pytest.mark.parametrize(("text", "day", "note"), [
    (f"Ok\n{HEADER}\n> paid 30 USD", "2026-01-05", ""),
    ("Ok\nOn Mon, Jan 5, 2026 at 10:00 AM Me\n<me@home.example> wrote:\n\n> Hello\n>\n> paid 30 USD", "2026-01-05", ""),
    ("Ok\nпн, 5 янв. 2026 г. в 10:00, Я <me@home.example>:\n> оплатил 30 USD", "2026-01-05", ""),
    (f"Ok\nOn Tue, Jan 6, 2026 at 9:00 AM T wrote:\n> Fine\n> {HEADER}\n>> paid 30 USD", "2026-01-05", ""),
    ("Ok\n> paid 30 USD", "2026-01-08", "Даты в цитате нет"),
    ("Ok, see you Jan 7, 2026\n> paid 30 USD", "2026-01-08", "Даты в цитате нет"),
    (f"Ok\n{HEADER.replace('2026', '2024')}\n> paid 30 USD", "2026-01-08", "о давней оплате 05.01.2024"),
], ids=["header", "two lines", "russian", "nested", "no header", "date without a header", "old"])
async def test_day_comes_from_the_header_of_the_quote(sqlite_db, text, day, note):
    await seed_receipts([_mail(text)])
    async with client(console_app()) as c:
        item, = await _items(c)
        assert item["day"] == day and item["classification"] == "unverified"
        assert note in item["reason"] and ("показана дата письма" in item["reason"]) is bool(note)


async def test_quote_of_the_last_month_is_shown_in_its_month(sqlite_db):
    await seed_receipts([_mail(QUOTE.replace("Jan 5", "Jan 30"), 2, month=2)])
    async with client(console_app()) as c:
        assert [i["day"] for i in await _items(c)] == ["2026-01-30"] and not await _items(c, "?month=2026-02")


@pytest.mark.parametrize("letter", [
    _mail("Your verification code 1234\n" + QUOTE), _mail("Veranda\n" + QUOTE), _mail(QUOTE, project="work"),
    _mail(QUOTE, meta={"subject": "Re: veranda"})], ids=["code", "foreign", "project", "subject"])
async def test_codes_and_foreign_projects_stay_hidden(sqlite_db, letter):
    await seed_receipts([letter])
    async with client(console_app()) as c:
        assert not await _items(c) and not await _history(c)


async def test_header_is_looked_for_one_level_above():
    body = f"{HEADER}\n> a\n>> b"
    when, header = receipt.quoted_on("Fine, see Jan 9, 2026\n" + body, body.index(chr(10) + '> ') + 25)
    assert f"{when:%Y-%m-%d}" == "2026-01-05" and header == HEADER.casefold()
    assert receipt.quoted_on(body, len(body) - 1) == (None, "")  # у цитаты в цитате своя шапка, здесь её нет
    assert receipt.quoted_on("no quote at all", 5) == (None, "")


@pytest.mark.parametrize("width", [375, 1280])
async def test_quoted_payment_is_marked_on_the_screen(served, chromium, width):
    today = ledger.today()
    await seed_receipts([{**_mail("Ok\n> paid 30 USD"), "occurred_at": datetime(today.year, today.month, today.day, 3)}])
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="На разбор", exact=True).click()
        await view.get_by_role("region", name="История транзакций").get_by_text("Из цитаты", exact=False).first.wait_for()
        await browser.shot(page, f"synthetic-finance-quoted-{width}")
        assert await browser.no_sideways_scroll(page) and not errors
    finally:
        await page.context.close()
