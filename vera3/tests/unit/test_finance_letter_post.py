"""Письма банка сами попадают в журнал, а одни деньги из двух источников считаются один раз. Данные выдуманы."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest
from console_kit import client, console_app
from dashboard.console.finance import (
    bidv,
    ledger,
    letter_post,
    mono_sync,
    own_accounts,
    review_queue,
)
from dashboard.console.studio_team import state as st
from test_finance import URL, entry
from test_finance_bidv import BETWEEN, CARD, DECLINED, _letter, card, refusal, transfer
from test_finance_feed import seed as seed_feed
from vera_shared.finance.explain_rules import TO_SELF, OwnerRule

pytestmark = pytest.mark.asyncio
MONTH, DAY = "2026-01", "2026-01-03"
SENT = datetime(2026, 1, 3, 5)
MINE = bidv.fingerprint("fixture", "1111xx2222")
CASH_OUT = card("250,000 VND", code="CASH1").replace("Retail", "ATM withdrawal")


@pytest.fixture(autouse=True)
def _allowed(monkeypatch):
    monkeypatch.setattr(letter_post, "_now", lambda: datetime(2026, 1, 1))
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))


async def book(key, **fields):
    extra = {k: fields.pop(k) for k in ("account_key", "target_key") if k in fields}
    record = ledger.Record(**{**entry(day=DAY, currency="VND", account="BIDV"), **fields})
    await st.edit(ledger.STORE, key, 0, {**record.clean(), "source": "Вручную", **extra})


async def own(number="1111xx2222", **fields):
    """Прежняя запись, в которой владелец уже назвал счёт своим."""
    await book(f"own-{number}", day="2025-11-01", amount="1", account_key=bidv.fingerprint("fixture", number), **fields)


async def spent(c) -> Decimal:
    """Расход месяца: календарь и журнал обязаны сойтись."""
    month = (await c.get(URL + "/calendar/month", params={"month": MONTH})).json()["totals"]["fact"]["out"]["by"].get("VND", 0)
    journal = (await c.get(URL, params={"month": MONTH})).json()["summaries"]["VND"]["expense"]
    assert Decimal(month) == Decimal(journal)
    return Decimal(month)


async def waiting(c):
    return [r for r in (await c.get(URL + "/queue", params={"month": MONTH})).json()["items"] if r["open"]]


async def test_letter_from_an_own_account_is_posted_without_confirmation(sqlite_db):
    await own()
    ident = await _letter("a", card(), CARD, SENT)
    await _letter("copy", card(), CARD, SENT)
    await _letter("no", refusal(), DECLINED, SENT)
    assert await letter_post.tick() == 1
    saved = await st.require(ledger.STORE, f"evt-{ident}-0")
    assert (saved["kind"], saved["amount"], saved["account"], saved["account_owner"]) == ("expense", "250000", "BIDV", "self")
    assert await letter_post.tick() == 0 and (await st.require(ledger.STORE, saved["id"]))["rev"] == 1
    async with client(console_app()) as c:
        assert await spent(c) == 250000 and not await waiting(c)
        archived = await c.post(f"{URL}/{saved['id']}", json={**entry(day=DAY, currency="VND", amount="250000"), "archived": True, "rev": 1})
        assert archived.status_code == 200
        assert await letter_post.tick() == 0  # отклонённое владельцем письмо не возвращается


async def test_letter_and_statement_line_are_one_expense(sqlite_db):
    await own()
    await _letter("a", card(), CARD, SENT)
    await book("line", amount="250000", title="Списание по выписке")
    await letter_post.tick()
    async with client(console_app()) as c:
        assert await spent(c) == 250000 and not await waiting(c)


async def test_two_equal_lines_ask_one_question_and_the_answer_settles_both(sqlite_db):
    await own()
    for code in ("AAAA1", "BBBB2"):
        await _letter(code, card(code=code), CARD, SENT)
    for key in ("one", "two"):
        await book(key, amount="250000", title=key)
    await letter_post.tick()
    async with client(console_app()) as c:
        [asked] = await waiting(c)
        assert asked["asks"] == "pair" and len(asked["twins"]) == 2
        body = {"pairs": [{"one": asked["ref"], "two": asked["twins"][0]["ref"], "same": True}]}
        assert (await c.post(URL + "/pairs", json=body)).json() == {"saved": 1}
        assert await spent(c) == 500000 and not await waiting(c)


async def test_withdrawn_and_spent_cash_is_one_expense(sqlite_db):
    await own()
    ident = await _letter("atm", CASH_OUT, CARD, SENT)
    await book("line", amount="250000", title="ATM по выписке")
    await book("lunch", amount="90000", title="Обед", account=own_accounts.CASH)
    await letter_post.tick()
    saved = await st.require(ledger.STORE, f"evt-{ident}-0")
    assert (saved["kind"], saved["target"]) == ("transfer", own_accounts.CASH)
    async with client(console_app()) as c:
        assert await spent(c) == 90000 and not await waiting(c)
        accounts = (await c.get(URL, params={"month": MONTH})).json()["summaries"]["VND"]["accounts"]
        assert {a["account"]: a["balance"] for a in accounts}[own_accounts.CASH] == "160000"


async def test_mono_withdrawal_goes_to_cash(sqlite_db):
    await seed_feed(sqlite_db, [])
    await letter_post.since()
    account = {"account": "Карта", "currency": "UAH", "cursor": 0}
    await st.put(mono_sync.STORE, "self", {"accounts": {"k": account}, "since": 1})
    at = int(SENT.timestamp())
    await st.put(mono_sync.CACHE, f"k:{MONTH}", {"items": {
        "a": {"day": DAY, "at": at, "amount": "-500", "description": "Банкомат, вигаданий"},
        "b": {"day": DAY, "at": at, "amount": "-30", "description": "Кофейня"}}})
    async with client(console_app()) as c:
        month = (await c.get(URL + "/calendar/month", params={"month": MONTH})).json()
    assert Decimal(month["totals"]["fact"]["out"]["by"]["UAH"]) == 30
    assert [(r["kind"], r["target"]) for r in month["rows"] if r["amount"] == "500"] == [("transfer", own_accounts.CASH)]


@pytest.mark.parametrize("mine", [True, False])
async def test_unknown_account_is_counted_and_asked_about_once(sqlite_db, mine):
    for code in ("AAAA1", "BBBB2"):
        await _letter(code, card(code=code), CARD, SENT)
    assert await letter_post.tick() == 2
    async with client(console_app()) as c:
        assert await spent(c) == 500000
        [asked] = await waiting(c)
        assert asked["asks"] == "account" and review_queue.waiting(asked)
        body = {"id": asked["id"], "rev": asked["rev"], "mine": mine}
        assert (await c.post(URL + "/accounts/answer", json=body)).json() == {"saved": 2}
        assert (await c.post(URL + "/accounts/answer", json=body)).status_code == 409
        await _letter("later", card(code="CCCC3"), CARD, SENT)
        assert await letter_post.tick() == 1
        assert await spent(c) == (750000 if mine else 0) and not await waiting(c)


async def test_payment_becomes_a_transfer_when_its_target_turns_out_to_be_own(sqlite_db):
    await own("MINE1")
    ident = await _letter("t", transfer(source="MINE1", target="MINE2"), BETWEEN, SENT)
    await letter_post.tick()
    key = f"evt-{ident}-0"
    assert (await st.require(ledger.STORE, key))["kind"] == "expense"
    await own("MINE2", account="Второй счёт")
    await letter_post.tick()
    saved = await st.require(ledger.STORE, key)
    assert (saved["kind"], saved["account"], saved["target"]) == ("transfer", "BIDV", "Второй счёт")
    ledger.Record(**{k: v for k, v in saved.items() if k in ledger.Record.model_fields})


@pytest.mark.parametrize(("answer", "kind", "category", "target"), [
    ("Еда и кафе", "expense", "Еда и кафе", ""), (TO_SELF, "transfer", "", own_accounts.ANOTHER)])
async def test_owner_answer_remembered_by_the_financier_names_the_letter(answer, kind, category, target):
    from test_finance_bidv import OWN, parse

    rule = OwnerRule(1, "Test Shop", answer, "out", "VND", exact=True, account_id=7, narrowed=False)
    body = letter_post.record(parse(card(), CARD, own=OWN), own_accounts.Accounts(own=frozenset({MINE})), [rule], {})
    assert (body["kind"], body["category"], body["target"]) == (kind, category, target)


def _said(key, owner, **extra):
    return {"id": key, "kind": "expense", "account": "Карта", "account_key": "k", "account_owner": owner, "payer": owner, **extra}


async def test_a_dispute_about_an_account_takes_the_trust_back():
    assert own_accounts.read([_said("a", "self")]).own == {"k"}
    assert own_accounts.read([_said("a", "other")]).foreign == {"k"}
    both = own_accounts.read([_said("a", "self"), _said("b", "other")])
    assert not both.own and not both.foreign and both.owner({"account_key": "k"}) == "unknown"
    assert both.owner({"account": "наличные"}) == "self"
