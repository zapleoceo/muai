"""Одна покупка в двух строках: подбор, решение владельца и агента, код операции банка. Данные выдуманы."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from itertools import permutations

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console.finance import (
    balances,
    bidv,
    budget_agent,
    fx_days,
    fx_sources,
    ledger,
    letter_post,
    letter_read,
    merchant_evidence,
    merchant_payment,
    own_accounts,
    same_purchase,
    statement_twins,
)
from dashboard.console.studio_team import state as st
from test_finance import URL, entry
from test_finance_bidv import CARD, OWN, _letter, card, parse, transfer
from test_finance_calendar_month import bank
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.pult_bridge import ACTOR, VIA_MCP

TODAY = date(2026, 12, 20)
DAYS = {f"2026-12-{n:02}": {"VND": "25000", "UAH": "40", "EUR": "0.8"} for n in range(1, 21)}


@pytest.fixture(autouse=True)
def _day(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    monkeypatch.setattr(ledger, "today", lambda: TODAY)


def row(key, amount, currency, day, **extra):
    """Проведённая запись журнала; письмо `evt-` по умолчанию от банка и с номером операции."""
    return {"id": key, "kind": "expense", "title": key, "amount": amount, "currency": currency, "account": "Карта", "origin": "ledger",
            "day": f"2026-12-{day:02}", "movement_day": f"2026-12-{day:02}", "proof": f"issuer:v1:{key}" if key.startswith("evt-") else "", "account_key": "card" if key.startswith("evt-") else "", **extra}


def found(*rows, refused=()):
    docs = [{"id": same_purchase.key(*pair), "pair": pair, "same": False} for pair in refused]
    groups = same_purchase.Groups(list(rows), same_purchase.Known(docs, DAYS))
    return {(a["id"], b["id"]) for a, b in statement_twins.find(groups, DAYS)}


def related(*rows):
    """Строки связаны сами или показаны похожими."""
    return bool(found(*rows) or same_purchase.Groups(list(rows), same_purchase.Known([], DAYS)).links)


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
    assert related(row("evt-1-0", "10", "USD", 5), charge) is expected


def test_no_rate_for_the_day_means_no_guess():
    rows = [row("evt-1-0", "10", "USD", 5), row("c", "250000", "VND", 5)]
    assert statement_twins.find(same_purchase.Groups(rows, same_purchase.Known()), {}) == []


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
    assert found(row("evt-1-0", "10", "USD", 3), row("evt-2-0", "10", "USD", 4, proof="")) == {("evt-2-0", "evt-1-0")}
    old = {"proof": "номер без имени банка", "account_key": ""}
    assert not found(row("evt-1-0", "10", "USD", 3, **old), row("evt-2-0", "10", "USD", 3))
    seller = {"account_key": ""}  # номер счёта продавца, а не операции банка
    assert found(row("evt-1-0", "10", "USD", 3, **seller), row("evt-2-0", "10", "USD", 4)) == {("evt-1-0", "evt-2-0")}


async def post(key, *, proof="", **fields):
    record = ledger.Record(**{**entry(day="2026-12-05"), **fields})
    await st.edit(ledger.STORE, key, 0, {**record.clean(), "source": "Fixture", "proof": proof})


async def purchase():
    for day, usd in DAYS.items():
        await st.put(fx_days.STORE, day, {"usd": usd})
    await post("evt-1-0", amount="10", title="Письмо", proof="p1")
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
        assert [s["ref"] for s in rows["evt-1-0"]["pair"]["links"]] == ["charge"] and rows["evt-1-0"]["state"] == "other"
        assert rows["charge"]["pair"]["counted"] and rows["charge"]["pair"]["links"][0]["by"] == "owner" and "twin" not in rows["charge"]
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


def said(one, two, same=True, by="owner"):
    """Записанное решение о двух строках."""
    return {"id": same_purchase.key(one["id"], two["id"]), "pair": [one["id"], two["id"]], "same": same, "by": by, "basis": "", "at": "",
            "seen": {r["id"]: same_purchase.facts(r) for r in (one, two)}}


@pytest.mark.parametrize("changed", [{"archived": True}, {"amount": "300000"}, {"currency": "EUR"}, {"day": "2026-12-07"},
                                     {"kind": "income"}, {"payer": "other"}, {"account": "Другой счёт"}, {"account_key": "other"}])
def test_changed_record_is_no_longer_linked(changed):
    """Подтверждали другие данные: обе суммы снова считаются, пока пару не сверят заново."""
    note, charge = ({k: v for k, v in r.items() if k != "movement_day"} for r in (row("evt-1-0", "10", "USD", 5), row("c", "251000", "VND", 6)))
    known = same_purchase.Known([said(note, charge)], DAYS)
    assert same_purchase.uncounted([note, charge], known) == {"evt-1-0"}
    assert not same_purchase.uncounted([note, {**charge, **changed}], known)


@pytest.mark.asyncio
async def test_agent_links_a_batch_with_grounds_or_nothing(sqlite_db):
    await purchase()
    await post("evt-2-0", amount="4", title="Второе письмо", proof="p2")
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
            for bad, code in (({**more, "basis": ""}, 422), ({**more, "two": "missing"}, 409), ({**more, "two": "charge"}, 409), ({**more, "one": "charge"}, 409)):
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
    assert {p["counted"] for p in linked["linked"]} == {"charge", "second"}
    assert {(p["by"], p["basis"]) for p in linked["linked"]} == {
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
async def test_a_line_without_the_account_identity_is_only_hinted_by_the_code(sqlite_db):
    """Код и карта сохраняются при записи строки и переживают правку, но у внесённой вручную строки счёт — только название."""
    key = "11111111-1111-4111-8111-111111111111"
    note = row("evt-1-0", "10", "USD", 5, account="Банк", **CODE)
    async with client(console_app()) as c:
        line = {**entry(amount="251000", currency="VND", day="2026-12-06"), "bank_code": "a1b2c3", "card": "2222"}
        assert (await c.post(f"{URL}/{key}", json=line)).status_code == 200
        edited = await c.post(f"{URL}/{key}", json={**entry(amount="251000", currency="VND", day="2026-12-06", title="Новое имя"), "rev": 1})
        assert edited.status_code == 200, edited.text
        assert (await c.post(f"{URL}/{key}", json={**line, "rev": 2, "card": "11112222"})).status_code == 422
    [saved] = await st.rows(ledger.STORE)
    assert (saved["title"], saved["bank_code"], saved["card"]) == ("Новое имя", "a1b2c3", "2222")
    assert not same_purchase.uncounted([note, saved], same_purchase.Known([], DAYS))
    assert found(note, saved)
    proven = {**saved, "account_key": note["account_key"]}
    assert same_purchase.uncounted([note, proven], same_purchase.Known([], DAYS)) == {"evt-1-0"}


CODE = {"bank_code": "A1B2C3", "card": "2222"}
NUMBER = "fixture-payment-187"


def test_exact_merchant_reference_beats_nearby_amount_and_keeps_existing_decisions():
    bank_note = row("evt-1-0", "25", "USD", 12, **merchant_payment.extract(
        f"Merchant reference: {NUMBER}", merchant_payment.BANK, "2222"))
    receipt = row("evt-2-0", "25.00", "USD", 3, proof="issuer:v1:receipt", account_key="",
                  **merchant_payment.extract(f"Merchant Reference: {NUMBER}\nVisa · 2222", merchant_payment.RECEIPT))
    other = {**receipt, "id": "evt-3-0", "day": bank_note["day"], "movement_day": bank_note["day"],
             **merchant_payment.extract("Merchant Reference: fixture-payment-188\nVisa · 2222", merchant_payment.RECEIPT)}
    rows = [bank_note, receipt, other]
    assert same_purchase.uncounted(rows, same_purchase.Known(active_day="2026-01-01")) == {bank_note["id"]}
    assert not found(*rows)
    owner = same_purchase.Known([said(bank_note, other), said(bank_note, receipt, same=False)], active_day="2026-01-01")
    groups = same_purchase.Groups(rows, owner)
    assert groups.silent() == {other["id"]}
    assert groups.linked(bank_note["id"], other["id"])["by"] == "owner"
    assert not related(bank_note, {**receipt, "card": "3333"})
    assert not related(bank_note, {**receipt, "amount": "25.01"})
    assert not related(bank_note, {**receipt, "currency": "EUR"})
    assert not same_purchase.Groups([*rows, {**receipt, "id": "evt-4-0"}], same_purchase.Known()).links
    incoming = {**bank_note, "classification": "receipt"}
    assert same_purchase.attached_evidence([receipt], [incoming], same_purchase.Known([
        said(bank_note, receipt, same=None)])) == {bank_note["id"]: receipt["id"]}
    assert not same_purchase.attached_evidence([receipt], [incoming], same_purchase.Known([
        said(bank_note, receipt, same=False)]))
    unverified = {**bank_note, "classification": "unverified"}
    confirmed_account = {**receipt, "account_key": bank_note["account_key"]}
    assert same_purchase.attached_evidence([confirmed_account], [unverified], same_purchase.Known()) == {
        bank_note["id"]: receipt["id"]}
    assert not same_purchase.attached_evidence([receipt], [unverified], same_purchase.Known())
    assert not same_purchase.attached_evidence([confirmed_account], [unverified, {**unverified, "id": "evt-5-0"}],
                                               same_purchase.Known())
    assert not same_purchase.attached_evidence([confirmed_account], [{**unverified, "classification": "declined"}],
                                               same_purchase.Known())
    assert not same_purchase.attached_evidence([confirmed_account], [{**unverified, "account_owner": "other"}],
                                               same_purchase.Known())


@pytest.mark.asyncio
async def test_existing_receipt_absorbs_numbered_bank_evidence_without_second_expense(sqlite_db):
    receipt_text = f"Total paid: 25.00 USD\nVisa · 2222\nMerchant reference: {NUMBER}"
    async with get_session() as db:
        event = EventRow(source="gmail", account="fixture", source_event_id="merchant-receipt-fixture", project="personal",
                         occurred_at=datetime(2026, 12, 3, 4), triage_status="done", content_text=receipt_text,
                         metadata_={"subject": "Payment receipt", "from": "receipts@example.test"})
        db.add(event)
        await db.flush()
        saved_key = f"evt-{event.id}-0"
    bank_id = await _letter("numbered-bank-fixture",
                            card("25.00 USD", at="12/12/2026 10:20:30") + f"\nMerchant Reference: {NUMBER}",
                            CARD, datetime(2026, 12, 12, 4))
    bank_key = f"evt-{bank_id}-0"
    await post(saved_key, amount="25", day="2026-12-03")
    await post("equal-amount", amount="25", day="2026-12-04")
    before = await st.rows(ledger.STORE)
    evidence = await letter_read.proposal(bank_key)
    assert evidence["merchant_ref"] == (await letter_read.proposal(saved_key))["merchant_ref"]
    assert evidence["card"] == "2222"
    page = await budget_agent.BudgetAgent.review("2026-12", size=None)
    assert page["items"] == []
    assert page["attached"][saved_key]["evidence"] == [saved_key, bank_key]
    assert await letter_post._write([evidence], own_accounts.read(before), datetime(2026, 12, 1)) == 0
    async with client(console_app()) as c:
        queue = await c.get(URL + "/queue", params={"month": "2026-12"})
        assert queue.status_code == 200 and queue.json()["count"] == 0
        response = await c.post(f"{URL}/{bank_key}", json=entry(amount="25", day="2026-12-12", separate=True))
        assert response.status_code == 409
    assert await st.rows(ledger.STORE) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("has_reference", [False, True])
async def test_recover_incomplete_merchant_proof_from_the_saved_receipts_source(sqlite_db, has_reference):
    async with get_session() as db:
        event = EventRow(
            source="gmail", account="fixture", source_event_id="incomplete-merchant-proof", project="personal",
            occurred_at=datetime(2026, 12, 3, 4), triage_status="done",
            content_text=f"Total paid: 25.00 USD\nTransaction ID: receipt-4712\nVisa · 2222\nMerchant reference: {NUMBER}",
            metadata_={"subject": "Payment receipt", "from": "receipts@example.test"},
        )
        db.add(event)
        await db.flush()
        receipt_key = f"evt-{event.id}-0"
    receipt = await letter_read.proposal(receipt_key)
    assert receipt["proof"].startswith("issuer:v1:") and receipt["merchant_ref"]
    await post(receipt_key, amount="25", day="2026-12-03", proof=receipt["proof"])
    if has_reference:
        saved = await st.require(ledger.STORE, receipt_key)
        await st.edit(ledger.STORE, receipt_key, saved["rev"], {**saved, "merchant_ref": receipt["merchant_ref"]})
    await post("similar-amount", amount="25", day="2026-12-04")
    bank_id = await _letter("incomplete-proof-bank",
                            card("25.00 USD", at="03/12/2026 10:20:30") + f"\nMerchant Reference: {NUMBER}",
                            CARD, datetime(2026, 12, 3, 4))
    bank_key = f"evt-{bank_id}-0"
    existing = await st.rows(ledger.STORE)
    page = await budget_agent.BudgetAgent.review("2026-12", size=None)
    assert page["merchant_evidence_refs"] == [receipt_key]
    assert set(page["attached"][receipt_key]["evidence"]) == {receipt_key, bank_key}
    assert await st.rows(ledger.STORE) == existing

    saved = await st.require(ledger.STORE, receipt_key)
    await st.edit(ledger.STORE, receipt_key, saved["rev"], {**saved, "card": "3333"})
    page = await budget_agent.BudgetAgent.review("2026-12", size=None)
    assert page["merchant_evidence_refs"] == []
    assert any(item["id"] == bank_key for item in page["items"])


@pytest.mark.asyncio
@pytest.mark.parametrize("received", [datetime(2026, 12, 12, 4), datetime(2027, 1, 9, 4)])
async def test_unposted_bank_evidence_replaces_weak_options_when_its_date_is_unverified(sqlite_db, monkeypatch, received):
    monkeypatch.setattr(ledger, "today", lambda: date(2027, 1, 12))
    async with get_session() as db:
        receipt = EventRow(source="gmail", account="fixture", source_event_id="weak-options-seller", project="personal",
                           occurred_at=datetime(2026, 12, 3, 4), triage_status="done",
                           content_text=f"Total paid: 25.00 USD\nVisa · 2222\nMerchant reference: {NUMBER}",
                           metadata_={"subject": "Payment receipt", "from": "receipts@example.test"})
        db.add(receipt)
        await db.flush()
        saved = f"evt-{receipt.id}-0"
    await post(saved, amount="25", day="2026-12-03")
    stored = await st.require(ledger.STORE, saved)
    await st.edit(ledger.STORE, saved, stored["rev"], {**stored, "account_key": bidv.fingerprint("fixture", "1111xx2222")})
    for n in range(5):
        await post(f"other-charge-{n}", amount="25", day=f"2026-12-0{4 + n % 3}")
    before = await st.rows(ledger.STORE)
    async with client(console_app()) as c:
        queue = (await c.get(URL + "/queue", params={"month": "2026-12"})).json()
        assert queue["count"] == 1
        assert set(queue["items"][0]["pair_review"]["options"]) == {f"other-charge-{n}" for n in range(5)}
        bank_id = await _letter("weak-options-bank",
                                card("25.00 USD", at="01/11/2026 10:20:30") + f"\nMerchant Reference: {NUMBER}",
                                CARD, received)
        bank_key = f"evt-{bank_id}-0"
        item = await letter_read.proposal(bank_key)
        assert item["classification"] == "unverified" and item["needs_review"] is True
        assert await st.find(ledger.STORE, bank_key) is None
        queue = (await c.get(URL + "/queue", params={"month": "2026-12"})).json()
        assert queue["count"] == 0 and queue["items"] == []
        if received.month == 1:
            january = (await c.get(URL + "/queue", params={"month": "2027-01"})).json()
            assert january["count"] == 0 and january["items"] == []
    page = await budget_agent.BudgetAgent.review("2026-12", size=None)
    assert page["attached"][saved]["evidence"] == [saved, bank_key]
    assert await st.rows(ledger.STORE) == before


@pytest.mark.parametrize(("note", "charge", "linked", "hinted"), [
    ({}, {"account_key": "card"}, True, False),
    ({"amount": "251000", "currency": "VND"}, {"account_key": "card"}, True, False),
    ({}, {}, False, True),  # счёт списания известен только по названию
    ({"account_key": ""}, {"account_key": "card"}, False, True),
    ({"account_key": ""}, {}, False, True),
    ({"card": ""}, {"account_key": "card", "card": ""}, False, True),
    ({}, {"account_key": "card", "card": ""}, False, True),
    ({}, {"account_key": "card", "card": "3333"}, False, True),
    ({"account": ""}, {"account": ""}, False, True),
    ({}, {"account": "Другая"}, False, True),
    ({}, {"account_key": "card", "account": "Новое имя"}, True, False),
    ({}, {"account_key": "other"}, False, False),  # названы одинаково, а счета разные
    ({}, {"account_key": "card", "amount": "300000"}, False, True),
    ({"amount": "250000", "currency": "VND"}, {"account_key": "card"}, False, True),
    ({"currency": "GBP"}, {"account_key": "card"}, False, True),  # курса нет
    ({}, {"account_key": "card", "kind": "income"}, False, False),
    ({}, {"account_key": "card", "day": 9}, False, False),
    ({}, {"account_key": "card", "day": 4}, False, False),
    ({}, {"account_key": "card", "bank_code": "ZZZ999"}, False, True)])
def test_bank_code_links_by_itself_only_when_everything_agrees(note, charge, linked, hinted):
    """Короткий код повторяется: без карты, счёта, направления, дня и суммы это только подсказка."""
    rows = [row("evt-1-0", **{"amount": "10", "currency": "USD", "day": 5, **CODE, **note}),
            row("c", **{"amount": "251000", "currency": "VND", "day": 6, **CODE, **charge})]
    for order in (rows, rows[::-1]):
        assert (same_purchase.uncounted(order, same_purchase.Known([], DAYS)) == {"evt-1-0"}) is linked
        assert bool(found(*order)) is hinted
        assert not same_purchase.uncounted(order, same_purchase.Known([said(*rows, same=False)], DAYS))
    again = [*rows, {**rows[1], "id": "more"}]
    assert not same_purchase.uncounted(again, same_purchase.Known([], DAYS))  # код повторился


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
    wanted = same_purchase.rate_days(await st.rows(ledger.STORE))
    assert [await fx_days.fill(wanted) for _ in range(3)] == [1, 1, 0]
    assert asked == ["2026-12-05", "2026-12-07", "2026-12-07"]
    days = await fx_days.load()
    assert fx_days.rate(days, "2026-12-05", "EUR", "VND") == 31250 and fx_days.rate(days, "2026-12-06", "USD", "VND") is None


@pytest.mark.asyncio
async def test_monthly_payment_is_linked_for_one_month_everywhere(sqlite_db):
    """Связано одно исполнение плана: письмо за ноябрь остаётся в суммах, план за декабрь тоже не пропадает."""
    await post("plan", kind="bill", title="Хостинг", amount="10", day="2026-10-05", repeat="monthly",
               payments={"2026-11": "2026-11-05", "2026-12": "2026-12-05"})
    await post("evt-1-0", title="Письмо", amount="10", day="2026-11-04", proof="p1")
    await post("evt-2-0", title="Письмо", amount="10", day="2026-12-04", proof="p2")

    async def sums(c, month):
        calendar = (await c.get(URL + "/calendar/month", params={"month": month})).json()["totals"]["fact"]["out"]["by"]["USD"]
        book = (await c.get(URL, params={"month": month})).json()["summaries"]["USD"]["expense"]
        return Decimal(calendar), Decimal(book)

    async def left(c):
        chart = (await c.get(URL + "/balances", params={"month": "2026-12"})).json()["currencies"]["USD"]["accounts"]
        return Decimal([v for v in chart[0]["values"] if v is not None][-1])
    await balances.save(balances.Snapshot(month="2026-10", currency="USD", rev=0, account="Банк", day=date(2026, 10, 1), balance=100))
    async with client(console_app()) as c:
        assert [await sums(c, m) for m in ("2026-11", "2026-12")] == [(20, 20), (20, 20)] and await left(c) == 60
        pair = {"one": "plan@2026-12-05", "two": "evt-2-0", "same": True}
        assert (await c.post(URL + "/pairs", json={"pairs": [pair]})).json() == {"saved": 1}
        assert [await sums(c, m) for m in ("2026-11", "2026-12")] == [(20, 20), (10, 10)] and await left(c) == 70


# Кто уже ответил × что просит агент → код ответа и сколько решений записано.
@pytest.mark.asyncio
@pytest.mark.parametrize("by", ["owner", "agent"])
@pytest.mark.parametrize("answer", [True, False])
@pytest.mark.parametrize("wish", [True, False, None])
async def test_agent_never_changes_the_owner_answer(sqlite_db, by, answer, wish):
    await purchase()

    async def say(c, same):
        body = {"pairs": [{"one": "evt-1-0", "two": "charge", "same": same, "basis": "Сверено"}]}
        return await c.post(URL + "/pairs", json=body)

    async def as_agent(c, same):
        mark = VIA_MCP.set(True)
        try:
            return await say(c, same)
        finally:
            VIA_MCP.reset(mark)
    async with client(console_app()) as c:
        assert (await (say if by == "owner" else as_agent)(c, answer)).status_code == 200
        before = await st.rows(same_purchase.STORE)
        reply = await as_agent(c, wish)
        if wish is answer:
            assert reply.json() == {"saved": 0} and await st.rows(same_purchase.STORE) == before
        elif by == "owner":
            assert reply.status_code == 409 and await st.rows(same_purchase.STORE) == before
        else:
            # Снять можно всегда, «разные» после «одна» — тоже; «одна» после «разные» сначала снимают.
            assert reply.status_code == (409 if wish else 200)
        assert (await say(c, None)).status_code == 200  # владелец снимает любое решение


TRIO = {"letter": ("evt-1-0", "10", "USD", 5, {}), "receipt": ("evt-2-0", "10", "USD", 6, {"proof": ""}), "charge": ("c", "251000", "VND", 6, {})}


@pytest.mark.parametrize("steps", list(permutations([("letter", "charge"), ("receipt", "charge"), ("receipt", "letter")], 2)))
@pytest.mark.parametrize("flip", [1, -1])
def test_letter_receipt_and_charge_become_one_purchase(steps, flip):
    """Любые две связи из трёх, в любом порядке: третья строка помечена до конца, сумма остаётся одна."""
    rows = {name: row(*args, **extra) for name, (*args, extra) in TRIO.items()}
    docs = []
    for n, (one, two) in enumerate(steps):
        known = same_purchase.Known(list(docs), DAYS)
        groups = same_purchase.Groups(list(rows.values())[::flip], known)
        assert len(groups.silent()) == n
        assert {side for pair in statement_twins.find(groups, DAYS) for side in map(ledger.ref, pair)} == {"evt-1-0", "evt-2-0", "c"}
        assert groups.joinable(rows[one]["id"], rows[two]["id"])
        docs.append(said(rows[one], rows[two]))
    groups = same_purchase.Groups(list(rows.values())[::flip], same_purchase.Known(docs, DAYS))
    assert groups.silent() == {"evt-1-0", "evt-2-0"} and not statement_twins.find(groups, DAYS)


def test_answer_different_holds_for_the_whole_purchase():
    rows = {name: row(*args, **extra) for name, (*args, extra) in TRIO.items()}
    docs = [said(rows["letter"], rows["charge"]), said(rows["receipt"], rows["charge"], same=False)]
    assert not statement_twins.find(same_purchase.Groups(list(rows.values()), same_purchase.Known(docs, DAYS)), DAYS)


@pytest.mark.parametrize(("fields", "only"), [({}, True), ({"category": "Еда"}, True), ({"category": "Другое"}, False),
                                              ({"classification": "unverified"}, False)])
def test_letters_about_different_operations_are_never_the_only_option(fields, only):
    rows = [row("evt-1-0", "60000", "VND", 5, category="Еда", classification="receipt"), row("evt-2-0", "60000", "VND", 6, proof="", **fields)]
    [(_, _, alone)] = statement_twins.suggested(same_purchase.Groups(rows, same_purchase.Known([], DAYS)), DAYS).values()
    assert alone is only


STATED = {"origin": "statement", "account_key": "", "status": "bank"}


@pytest.mark.parametrize(("one", "two", "alike"), [
    ({"account_key": "a"}, {"account_id": "a", **STATED}, True),
    ({"account_key": "a"}, {"account_id": "b", **STATED}, False),
    ({"account_key": "a", "account": "Имя"}, {"account_id": "a", "account": "Другое имя", **STATED}, True),
    ({"account_key": "", "proof": ""}, {"account_id": "b", **STATED}, True)])
def test_accounts_are_compared_by_identity_not_by_name(one, two, alike):
    """Два счёта с одной подписью — разные; один счёт под двумя именами — тот же. Чек счёта не знает."""
    rows = [row("evt-1-0", "10", "USD", 5, **one), row("statement:1", "10", "USD", 5, **two)]
    assert related(*rows) is alike


@pytest.mark.parametrize("side", [0, 1])
@pytest.mark.parametrize(("change", "holds"), [({"account": "Новое имя"}, True), ({"account_key": "b", "account_id": "b"}, False)])
def test_rename_keeps_the_link_and_another_account_breaks_it(side, change, holds):
    rows = [row("evt-1-0", "10", "USD", 5, account_key="a"), row("statement:1", "10", "USD", 5, **{**STATED, "account_id": "a"})]
    known = same_purchase.Known([said(*rows)], DAYS)
    if side:
        change = {k: v for k, v in change.items() if k != "account_key"}
    rows[side] = {**rows[side], **change}
    assert bool(same_purchase.Groups(rows, known).silent()) is holds


@pytest.mark.asyncio
@pytest.mark.parametrize("same", [True, False])
async def test_only_the_owner_answers_when_there_is_a_choice(sqlite_db, same):
    await purchase()
    await post("again", amount="251000", currency="VND", title="Ещё списание", day="2026-12-06")
    body = {"pairs": [{"one": "evt-1-0", "two": "charge", "same": same, "basis": "Похоже"}]}
    async with client(console_app()) as c:
        mark = VIA_MCP.set(True)
        try:
            assert (await c.post(URL + "/pairs", json=body)).status_code == 409
        finally:
            VIA_MCP.reset(mark)
        assert await st.rows(same_purchase.STORE) == []
        assert (await c.post(URL + "/pairs", json=body)).json() == {"saved": 1}


def test_rows_far_apart_are_not_compared(monkeypatch):
    """Полный перебор истории занимал Пульт на секунды; дальше трёх дней пары не бывает."""
    rows = [row(f"evt-{n}-0", "10", "USD", 1 + n % 19) for n in range(1, 58)] + [row(f"c{n}", "10", "USD", 1 + n % 19) for n in range(1, 58)]
    groups = same_purchase.Groups(rows, same_purchase.Known([], DAYS))
    apart, real = [], statement_twins.equal
    monkeypatch.setattr(statement_twins, "equal", lambda one, two: apart.append(abs(same_purchase.days_apart(one, two))) or real(one, two))
    assert statement_twins.find(groups, DAYS)
    assert apart and max(apart) <= same_purchase.NEAR


# Deliberately invented payment/card values; the only real shapes are the issuer formats.
META_SENDER = "Meta for Business <fixture@business-updates.facebook.com>"
META_SUBJECT = "Сведения об оплате"
META_REF = "SYNTH9REF42"
META_TEXT = ("Это не счет на оплату\nСведения об оплате\nTOTAL: 2,20 $ (USD)\n"
             "Способ оплаты: MasterCard\u00a0····\u00a01234\nКонтрольный номер: " + META_REF)


META_FLAT_TEXT = (
    "Это не счет на оплатуСведения об оплатеСумма по счету: 2,20 $ (USD) "
    "Диапазон дат: 1-5 декабря Тип товара: Meta реклама "
    "Основание для выставления счета: порога оплаты в размере 2,00 $. "
    "Способ оплаты: MasterCard ···· 1234 Контрольный номер: " + META_REF +
    " Кампания: Synthetic Сумма: 2,00 $ TAX: (10 %) 0,20 $TOTAL: 2,20 $ (USD)"
)


def _facebook_bank(reference=META_REF, code="765432"):
    return card("2.20 USD", at="05/12/2026 10:20:30", code=code, number="9876xx1234").replace(
        "Test Shop", f"FACEBK *{reference}")


@pytest.mark.parametrize("meta_text", [META_TEXT, META_TEXT.replace("\n", " ")])
def test_localized_meta_and_official_bidv_have_the_same_exact_reference(meta_text):
    arrived = datetime(2026, 12, 5, 5)
    meta = parse(meta_text, META_SUBJECT, META_SENDER, at=arrived)
    bank_note = parse(_facebook_bank(), CARD, at=arrived)
    assert (meta["kind"], meta["classification"], meta["currency"], Decimal(meta["amount"])) == (
        "expense", "receipt", "USD", Decimal("2.20"))
    assert meta["card"] == bank_note["card"] == "1234"
    assert meta["merchant_ref"] == bank_note["merchant_ref"]
    assert meta["merchant_side"] == "receipt" and bank_note["merchant_side"] == "bank"
    assert bank_note["bank_code"] == "765432"
    assert parse(_facebook_bank(code="654321"), CARD, at=arrived)["merchant_ref"] == meta["merchant_ref"]
    assert parse(_facebook_bank("SYNTH8REF43"), CARD, at=arrived)["merchant_ref"] != meta["merchant_ref"]


@pytest.mark.parametrize("changed", [
    META_TEXT.replace("Это не счет на оплату", "Это счет на оплату"),
    META_TEXT.replace("Сведения об оплате", "Предложение"),
    META_TEXT.replace("Контрольный номер:", "Номер заказа:"),
    META_TEXT + "\nКонтрольный номер: SYNTH8REF43",
])
def test_localized_control_reference_requires_the_paid_form_and_is_unique(changed):
    assert not merchant_payment.from_letter(changed, None, True,
                                            meta_paid=merchant_payment.meta_paid_form(changed, META_SENDER.split("<")[1][:-1])).get("merchant_ref")


def test_scoped_labels_do_not_turn_approval_codes_or_unrelated_sources_into_references():
    arrived = datetime(2026, 12, 5, 5)
    assert not merchant_payment.meta_paid_form(META_TEXT, "fixture@business-updates.facebook.com.example")
    assert not merchant_payment.extract(META_TEXT, merchant_payment.RECEIPT)
    assert not merchant_payment.extract(_facebook_bank(), merchant_payment.BANK, "1234")
    assert not parse(card("2.20 USD", at="05/12/2026 10:20:30", number="9876xx1234"),
                     CARD, at=arrived).get("merchant_ref")
    assert not parse(_facebook_bank(), CARD, "care@bidv.com.vn.example", at=arrived).get("merchant_ref")
    assert not parse(_facebook_bank(), CARD.replace("THÀNH CÔNG", "KHÔNG THÀNH CÔNG"),
                     at=arrived).get("merchant_ref")


@pytest.mark.asyncio
@pytest.mark.parametrize(("meta_text", "position"), [(META_TEXT, 0), (META_FLAT_TEXT, 3)])
async def test_localized_historical_receipt_absorbs_exact_bank_evidence_before_five_weak_options(
        sqlite_db, meta_text, position):
    async with get_session() as db:
        event = EventRow(source="gmail", account="fixture", source_event_id="synthetic-meta",
                         project="personal", occurred_at=datetime(2026, 12, 5, 4), triage_status="done",
                         content_text=meta_text, metadata_={"subject": META_SUBJECT, "from": META_SENDER})
        db.add(event)
        await db.flush()
        saved = f"evt-{event.id}-{position}"
    await post(saved, amount="2.20", day="2026-12-05")
    for n in range(5):
        await post(f"equal-synthetic-{n}", amount="2.20", day="2026-12-05")
    before = await st.rows(ledger.STORE)
    async with client(console_app()) as c:
        queue = (await c.get(URL + "/queue", params={"month": "2026-12"})).json()
        assert queue["count"] == 1
        assert set(queue["items"][0]["pair_review"]["options"]) == {f"equal-synthetic-{n}" for n in range(5)}
        bank_id = await _letter("synthetic-facebook-bank", _facebook_bank(), CARD, datetime(2026, 12, 5, 5))
        bank_key = f"evt-{bank_id}-0"
        evidence = await letter_read.proposal(bank_key)
        assert evidence["merchant_ref"] == (await letter_read.proposal(saved))["merchant_ref"]
        assert evidence["classification"] == "receipt" and evidence["card"] == "1234"
        queue = (await c.get(URL + "/queue", params={"month": "2026-12"})).json()
        assert queue["count"] == 0 and queue["items"] == []
        page = await budget_agent.BudgetAgent.review("2026-12", size=None)
        assert page["attached"][saved]["evidence"] == [saved, bank_key]
        assert await letter_post._write([evidence], own_accounts.read(before), datetime(2026, 12, 1)) == 0
    assert await st.rows(ledger.STORE) == before
    # The exact reference does not relax owner decisions or account identity.
    proof = await merchant_evidence.fields(before)
    attached = same_purchase.Known(evidence=proof)
    confirmed = {**evidence, "classification": "unverified"}
    assert not same_purchase.attached_evidence(before, [confirmed], attached)
    exact_saved = next(r for r in before if r["id"] == saved)
    assert same_purchase.attached_evidence([{**exact_saved, "account_key": evidence["account_key"]}],
                                           [confirmed], attached) == {bank_key: saved}
    assert not same_purchase.attached_evidence(before, [{**evidence, "payer": "other"}], attached)
    assert not same_purchase.attached_evidence(before, [{**evidence, "card": "5678"}], attached)
    assert not same_purchase.attached_evidence(before, [{**evidence, "amount": "2.21"}], attached)
    assert not same_purchase.attached_evidence(before, [{**evidence, "currency": "EUR"}], attached)
    assert not same_purchase.attached_evidence([{**exact_saved, "account_key": "different-account"}],
                                               [evidence], attached)
    assert not same_purchase.attached_evidence(before, [evidence], same_purchase.Known(
        [said(evidence, exact_saved, same=False)], evidence=proof))
