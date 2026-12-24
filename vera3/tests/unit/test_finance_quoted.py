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


async def test_many_quotes_of_one_payment_are_one_row_until_it_is_decided(sqlite_db):
    deeper = QUOTE.replace("> I paid", "> > I paid")
    await seed_receipts([_mail(QUOTE, 8), _mail(deeper, 9), _mail(QUOTE + "\n> yes, paid 30 USD", 10), _mail(QUOTE, 8, "t2")])
    async with client(console_app()) as c:
        assert {i["id"] for i in await _items(c)} == {"evt-1-0", "evt-4-0"}  # вторая переписка — отдельная оплата
        assert len(await _history(c)) == 2
        await write(c, entry(amount="30", day="2026-01-05", account="Карта", separate=True), "evt-1-0")
        assert [i["id"] for i in await _items(c)] == ["evt-4-0"]
        assert {r["id"]: r["posted"] for r in await _history(c)} == {"evt-1-0": True, "evt-4-0": False}


async def test_another_sum_in_the_quote_is_another_payment(sqlite_db):
    await seed_receipts([_mail(QUOTE), _mail(f"Ok\n{HEADER}\n> I paid 31 USD\n> The price is 32 USD", 9)])
    async with client(console_app()) as c:
        assert {i["amount"] for i in await _items(c)} == {"30", "31"}  # цена без слова об оплате не показывается


async def test_quote_adds_nothing_to_a_row_of_the_same_thread(sqlite_db):
    await seed_receipts([_mail("Receipt charged 30 USD", 5), _mail(QUOTE), _mail(f"I paid 30 USD\n{QUOTE}", 9, "t2")])
    async with client(console_app()) as c:
        items = await _items(c)
        assert {i["id"] for i in items} == {"evt-1-0", "evt-3-0"} and not any("Из цитаты" in i["reason"] for i in items)


@pytest.mark.parametrize("archived", [False, True], ids=["posted", "rejected"])
@pytest.mark.parametrize("hidden", [False, True], ids=["readable", "own letter"])
async def test_quote_adds_nothing_to_a_decision_of_the_same_thread(sqlite_db, archived, hidden):
    await seed_receipts([OWN if hidden else _mail("Receipt charged 30 USD", 5), _mail(QUOTE), _mail(QUOTE, 9)])
    async with client(console_app()) as c:
        body = ledger.Record(**{**entry(amount="30", day="2026-01-05"), "archived": archived}).clean()
        await st.edit(ledger.STORE, "evt-1-0", 0, {**body, "proof": "", "source": "Почта"})
        assert not await _items(c)
        assert not [r for r in await _history(c) if not r["posted"]]


async def test_offer_or_refusal_is_not_a_trace_of_the_payment(sqlite_db):
    await seed_receipts([_mail("special price 30 USD, payment by card", 4), _mail("Payment declined 30 USD", 5), _mail(QUOTE)])
    async with client(console_app()) as c:
        assert [i["id"] for i in await _items(c) if i["needs_review"]] == ["evt-3-0"]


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
    assert f"{receipt.quoted_on(body, body.index(chr(10) + '> ') + 3):%Y-%m-%d}" == "2026-01-05"
    assert receipt.quoted_on(body, len(body) - 1) is None  # у цитаты в цитате своя шапка, здесь её нет
    assert receipt.quoted_on("no quote at all", 5) is None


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
