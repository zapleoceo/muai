"""Одна покупка в двух строках: подбор, решение владельца и агента, код операции банка. Данные выдуманы."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console.finance import (
    fx_days,
    fx_sources,
    ledger,
    same_purchase,
    statement_twins,
)
from dashboard.console.studio_team import state as st
from test_finance import URL, entry
from test_finance_bidv import CARD, OWN, card, parse, transfer
from test_finance_calendar_month import bank
from vera_shared.pult_bridge import ACTOR, VIA_MCP

TODAY = date(2026, 12, 20)
DAYS = {f"2026-12-{n:02}": {"VND": "25000", "UAH": "40", "EUR": "0.8"} for n in range(1, 21)}


@pytest.fixture(autouse=True)
def _day(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    monkeypatch.setattr(ledger, "today", lambda: TODAY)


def row(key, amount, currency, day, **extra):
    return {"id": key, "kind": "expense", "title": key, "amount": amount, "currency": currency, "account": "Карта", "origin": "ledger",
            "day": f"2026-12-{day:02}", "movement_day": f"2026-12-{day:02}", "proof": f"issuer:v1:{key}" if key.startswith("evt-") else "", **extra}


def found(*rows, refused=()):
    pairs = statement_twins.find(list(rows), DAYS, {same_purchase.key(*pair) for pair in refused})
    return {(a["id"], b["id"]) for a, b in pairs}


@pytest.mark.parametrize(("charge", "expected"), [
    (row("c", "251000", "VND", 5), True),
    (row("c", "251000", "VND", 8), True),
    (row("c", "251000", "VND", 9), False),  # четвёртый день
    (row("c", "251000", "VND", 4), False),  # раньше письма
    (row("c", "253000", "VND", 5), False),  # курс дальше процента
    (row("c", "251000", "VND", 5, account="Другая"), False),
    (row("c", "251000", "VND", 5, kind="refund"), False),
    (row("c", "10", "USD", 5), True),
    (row("c", "10", "USD", 4), False),
    (row("evt-9-0", "251000", "VND", 5), False)])
def test_letter_in_dollars_and_charge_in_dong(charge, expected):
    assert bool(found(row("evt-1-0", "10", "USD", 5), charge)) is expected


def test_no_rate_for_the_day_means_no_guess():
    rows = [row("evt-1-0", "10", "USD", 5), row("c", "250000", "VND", 5)]
    assert statement_twins.find(rows, {}, set()) == []


def test_one_charge_is_not_offered_to_two_letters():
    """Второму письму подходит только второе списание, значит первому остаётся первое."""
    letters = [row("evt-1-0", "10", "USD", 3), row("evt-2-0", "10", "USD", 6)]
    charges = [row("a", "250000", "VND", 4), row("b", "250000", "VND", 6)]
    assert found(*letters, *charges) == {("evt-1-0", "a"), ("evt-2-0", "b")}


def test_equal_charges_are_all_shown_and_none_is_chosen():
    letters = [row("evt-1-0", "10", "USD", 3), row("evt-2-0", "10", "USD", 3)]
    charges = [row("a", "250000", "VND", 4), row("b", "250000", "VND", 5)]
    everything = {(x["id"], y["id"]) for x in letters for y in charges}
    assert found(*letters, *charges) == everything
    assert found(letters[0], *charges) == {("evt-1-0", "a"), ("evt-1-0", "b")}
    assert found(*letters, *charges, refused=[("evt-1-0", "a")]) == {("evt-1-0", "b"), ("evt-2-0", "a")}


def test_possible_pairs_match_a_full_search():
    """Быстрый отбор сверен с перебором на всех двудольных графах 3 на 3."""
    def best(edges):
        if not edges:
            return 0
        (left, right), *rest = edges
        return max(best(rest), 1 + best([e for e in rest if e[0] != left and e[1] != right]))
    cells = [(left, right) for left in range(3) for right in range(3)]
    for mask in range(512):
        edges = [cell for n, cell in enumerate(cells) if mask >> n & 1]
        fit = {(a, b) for a, b in edges if 1 + best([e for e in edges if e[0] != a and e[1] != b]) == best(edges)}
        assert set(statement_twins.possible({n: [b for a, b in edges if a == n] for n in range(3)})) == fit


def test_two_numbered_payments_are_two_purchases():
    assert not found(row("evt-1-0", "10", "USD", 3), row("evt-2-0", "10", "USD", 3))
    assert found(row("evt-1-0", "10", "USD", 3), row("evt-2-0", "10", "USD", 4, proof="")) == {("evt-1-0", "evt-2-0")}


async def post(key, **fields):
    await st.edit(ledger.STORE, key, 0, {**ledger.Record(**{**entry(day="2026-12-05"), **fields}).clean(), "source": "Fixture"})


async def purchase():
    for day, usd in DAYS.items():
        await st.put(fx_days.STORE, day, {"usd": usd})
    await post("evt-1-0", amount="10", title="Письмо")
    await post("charge", amount="251000", currency="VND", title="Списание", day="2026-12-06")


async def spent(c):
    """Расход месяца по календарю, по журналу и остаток на графике: везде деньги должны считаться одинаково."""
    month = (await c.get(URL + "/calendar/month", params={"month": "2026-12"})).json()
    book = (await c.get(URL, params={"month": "2026-12"})).json()
    chart = (await c.get(URL + "/balances", params={"month": "2026-12"})).json()["currencies"]
    days = {code: sum(Decimal(d["fact"]["out"]["by"].get(code, 0)) for d in month["days"]) for code in ("USD", "VND")}
    fact = {code: Decimal(month["totals"]["fact"]["out"]["by"].get(code, 0)) for code in ("USD", "VND")}
    journal = {code: Decimal(book["summaries"][code]["expense"]) if code in book["summaries"] else Decimal(0) for code in ("USD", "VND")}
    assert days == fact == journal
    assert set(chart) == {code for code, value in fact.items() if value}
    assert len(month["rows"]) == len(book["items"]) == 2  # обе строки видны всегда
    return fact, {r["id"]: r for r in month["rows"]}


@pytest.mark.asyncio
async def test_owner_links_and_unlinks_without_touching_the_records(sqlite_db):
    await purchase()
    before = await st.rows(ledger.STORE)
    async with client(console_app()) as c:
        both = {"USD": Decimal(10), "VND": Decimal(251000)}
        fact, rows = await spent(c)
        assert fact == both and rows["evt-1-0"]["twins"][0]["ref"] == "charge" and rows["charge"]["twin"] == "maybe"

        async def say(same):
            reply = await c.post(URL + "/pairs", json={"pairs": [{"one": "evt-1-0", "two": "charge", "same": same}]})
            assert reply.status_code == 200, reply.text
        await say(True)
        fact, rows = await spent(c)
        assert fact == {"USD": 0, "VND": Decimal(251000)}
        assert rows["evt-1-0"]["pair"]["ref"] == "charge" and rows["evt-1-0"]["state"] == "other"
        assert rows["charge"]["pair"]["counted"] and rows["charge"]["pair"]["by"] == "owner" and "twin" not in rows["charge"]
        await say(None)
        fact, rows = await spent(c)
        assert fact == both and rows["charge"]["twin"] == "maybe"
        await say(False)
        fact, rows = await spent(c)
        assert fact == both and not any("twin" in r or "pair" in r for r in rows.values())
        assert [len(d["pair"]) for d in (await c.get(URL + "/pairs")).json()["different"]] == [2]
    assert await st.rows(ledger.STORE) == before
    [doc] = await st.rows(same_purchase.STORE)
    assert [step["same"] for step in doc["was"]] == [True, None]


@pytest.mark.asyncio
async def test_archived_charge_returns_the_letter_to_the_sums(sqlite_db):
    await purchase()
    await st.put(same_purchase.STORE, same_purchase.key("evt-1-0", "charge"), {
        "rev": 1, "pair": ["charge", "evt-1-0"], "same": True, "by": "owner", "basis": "", "at": ""})
    book = await st.rows(ledger.STORE)
    docs = await st.rows(same_purchase.STORE)
    assert same_purchase.uncounted(book, docs) == {"evt-1-0"}
    assert not same_purchase.uncounted([{**r, "archived": r["id"] == "charge"} for r in book], docs)


@pytest.mark.asyncio
async def test_agent_links_a_batch_with_grounds_or_nothing(sqlite_db):
    await purchase()
    await post("evt-2-0", amount="4", title="Второе письмо")
    await post("second", amount="100000", currency="VND", title="Второе списание")
    good = {"one": "evt-1-0", "two": "charge", "same": True, "basis": "Сверено по письму и выписке"}
    more = {"one": "evt-2-0", "two": "second", "same": True, "basis": "То же"}
    marks = VIA_MCP.set(True), ACTOR.set("hub/dot")
    try:
        async with client(console_app()) as c:
            suggested = (await c.get(URL + "/pairs")).json()["suggested"]
            assert [(p["one"]["ref"], p["two"]["ref"], p["only"], p["days"]) for p in suggested] == [
                ("evt-1-0", "charge", True, 1), ("evt-2-0", "second", True, 0)]
            assert Decimal(suggested[0]["market_rate"]) == 25000
            for bad, code in (({**more, "basis": ""}, 422), ({**more, "two": "missing"}, 409), ({**more, "two": "charge"}, 409)):
                assert (await c.post(URL + "/pairs", json={"pairs": [good, bad]})).status_code == code
                assert await st.rows(same_purchase.STORE) == []
            assert (await c.post(URL + "/pairs", json={"pairs": [good, more]})).json() == {"saved": 2}
            again = {**good, "two": "second"}
            assert (await c.post(URL + "/pairs", json={"pairs": [again]})).status_code == 409
            linked = (await c.get(URL + "/pairs")).json()
    finally:
        VIA_MCP.reset(marks[0])
        ACTOR.reset(marks[1])
    assert linked["suggested"] == [] and len(linked["linked"]) == 2
    assert {(p["other"]["by"], p["other"]["basis"]) for p in linked["linked"]} == {
        ("agent:hub/dot", "Сверено по письму и выписке"), ("agent:hub/dot", "То же")}


@pytest.mark.asyncio
async def test_bank_statement_row_gives_way_to_the_linked_record(sqlite_db, monkeypatch):
    """Запись журнала полнее строки выписки, поэтому в суммах остаётся она, а журнал своей суммы не теряет."""
    await bank(sqlite_db, monkeypatch, ("Кофейня", None, -50, 10), title="Лодка", planned=False)
    await post("coffee", title="Кофейня", amount="50", currency="VND", account="", day="2026-12-12")
    async with client(console_app()) as c:
        async def read():
            data = (await c.get(URL + "/calendar/month", params={"month": "2026-12"})).json()
            return data["totals"]["fact"]["out"]["by"]["VND"], {r["origin"]: r for r in data["rows"]}
        total, rows = await read()
        assert Decimal(total) == 100
        body = {"pairs": [{"one": rows["statement"]["ref"], "two": "coffee", "same": True}]}
        assert (await c.post(URL + "/pairs", json=body)).status_code == 200
        total, rows = await read()
        assert Decimal(total) == 50 and (rows["ledger"]["state"], rows["statement"]["state"]) == ("fact", "other")
        assert (await c.get(URL, params={"month": "2026-12"})).json()["summaries"]["VND"]["expense"] == "50"


def test_letters_keep_the_code_and_the_card():
    read = parse(card(), CARD, own=OWN)
    assert (read["bank_code"], read["card"]) == ("A1B2C3", "2222")
    read = parse(transfer(), "Interbank transfer receipt", own=OWN)
    assert (read["bank_code"], read["card"]) == ("001ab-CD2", "")


@pytest.mark.asyncio
async def test_statement_line_with_the_code_is_linked_by_itself(sqlite_db):
    """Код и карта сохраняются при записи строки выписки и переживают обычную правку."""
    key = "11111111-1111-4111-8111-111111111111"
    note = row("evt-1-0", "10", "USD", 5, bank_code="A1B2C3", card="2222")
    async with client(console_app()) as c:
        line = {**entry(amount="251000", currency="VND", day="2026-12-06"), "bank_code": "a1b2c3", "card": "2222"}
        assert (await c.post(f"{URL}/{key}", json=line)).status_code == 200
        edited = await c.post(f"{URL}/{key}", json={**entry(amount="251000", currency="VND", day="2026-12-06", title="Новое имя"), "rev": 1})
        assert edited.status_code == 200, edited.text
        assert (await c.post(f"{URL}/{key}", json={**line, "rev": 2, "card": "11112222"})).status_code == 422
    [saved] = await st.rows(ledger.STORE)
    assert (saved["title"], saved["bank_code"], saved["card"]) == ("Новое имя", "a1b2c3", "2222")
    [link] = same_purchase.links([note, saved], [])
    assert (link.other["id"], link.by) == ("evt-1-0", "bank")
    for changed in ({"card": "3333"}, {"bank_code": "ZZZ999"}, {"day": "2026-12-10"}):
        assert not same_purchase.links([note, {**saved, **changed}], [])
    assert not same_purchase.links([note, saved, {**saved, "id": "more"}], [])  # код повторился
    refused = {"id": same_purchase.key("evt-1-0", key), "pair": ["evt-1-0", key], "same": False}
    assert not same_purchase.links([note, saved], [refused])


@pytest.mark.asyncio
async def test_day_rates_are_read_once_and_only_for_letters_in_another_currency(sqlite_db, monkeypatch):
    await post("evt-1-0", amount="10")
    await post("evt-2-0", amount="10", day="2026-12-07")
    await post("evt-3-0", amount="10", day="2026-12-08", account="Другая карта")
    await post("charge", amount="251000", currency="VND")
    asked = []

    async def usd_on(day):
        asked.append(day)
        if day == "2026-12-07" and asked.count(day) == 1:
            raise httpx.ConnectError("нет связи")
        return DAYS[day]
    monkeypatch.setattr(fx_sources, "usd_on", usd_on)
    assert [await fx_days.fill() for _ in range(3)] == [1, 1, 0]
    assert asked == ["2026-12-05", "2026-12-07", "2026-12-07"]
    days = await fx_days.load()
    assert fx_days.rate(days, "2026-12-05", "EUR", "VND") == 31250 and fx_days.rate(days, "2026-12-06", "USD", "VND") is None
