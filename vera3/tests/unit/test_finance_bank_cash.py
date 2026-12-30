"""Все счета, переводы и заказы в тестах вымышлены."""
from __future__ import annotations

from datetime import date, datetime

import pytest
import test_finance_poster as kit
from dashboard.console.finance import (
    accounts_api,
    calendar_facts,
    ledger,
    letter_post,
    mono,
    mono_sync,
    overview,
    own_accounts,
    poster,
    poster_rows,
    poster_sync,
    same_purchase,
    statement_twins,
)
from dashboard.console.studio_team import state as st
from test_finance_deposit_expense import deposit, month
from test_finance_letter_post import CARD, MINE, SENT, _letter, card, own
from test_finance_pairs import row
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.finance.deposit_repo import ORDER

server, cafe = kit.server, kit.cafe


def test_exact_letter_and_statement_count_once_but_conflicts_and_rejections_stand():
    note = row("evt-1-0", "10", "USD", 5)
    charge = row("statement:a", "10.00", "USD", 5, origin="statement", account_id="card", status="bank")
    records = [charge, note]
    groups = same_purchase.Groups(records, same_purchase.Known())
    same_purchase.show(groups)
    assert groups.silent() == {"statement:a"}
    assert calendar_facts.state(note) == "fact" and calendar_facts.state(charge) == "other"
    no = {"id": same_purchase.key("evt-1-0", "statement:a"), "same": False}
    assert not same_purchase.Groups(records, same_purchase.Known([no])).links
    for extra in ({"account_id": "other"}, {"status": "hold"}, {"movement_day": "2026-12-06"},
                  {"kind": "income"}, {"account_owner": "other"}, {"currency": "EUR"}, {"conflict": True}):
        assert not same_purchase.Groups([note, {**charge, **extra}], same_purchase.Known()).links
    assert not same_purchase.Groups([*records, {**charge, "id": "statement:b"}], same_purchase.Known()).links


@pytest.mark.asyncio
async def test_atm_then_cash_cafe_order_costs_once(sqlite_db, cafe, monkeypatch):
    await st.put(*ledger.AUTOSTART, {"day": "2026-01-01"})
    deposit(cafe, "2")
    cafe.answers[poster.CHECKS] = {"response": [
        kit.check("11", 0, payed_sum="9000", payed_cash="9000", payed_card="0")]}
    cafe.flows = {"70": [], "71": [], "80": []}
    await poster_sync.tick()
    at = int(datetime(2026, 1, 7, 9, tzinfo=st.TZ).timestamp())

    async def fake(token, path):
        return [{"id": "x", "time": at, "amount": -9000, "balance": 50000, "mcc": 6011}]

    monkeypatch.setattr(mono, "_get", fake)
    account = {"account": "Test", "ref": "test", "key": "a", "currency": "VND"}
    txs, _ = await mono.statement("fixture", account, at - 1, at + 1)
    await st.put(mono_sync.STORE, "self", {"account_owner": "self", "accounts": {"a": account}})
    await st.put(mono_sync.CACHE, "a:2026-01", {"items": txs})
    amount, items = await month()
    [atm] = [r for r in items if r["origin"] == "statement"]
    [order] = [r for r in items if r["kind"] == ORDER]
    assert atm["kind"] == "transfer" and atm["target"] == order["account"] == poster_rows.CASH
    assert atm["target_id"] == order["account_id"]
    assert order["status"] == poster_rows.SPENT and "справочно" not in order["note"]
    assert amount == 90
    assert (await overview.read())["accounts"].count(poster_rows.CASH) == 1


def test_charge_with_no_account_does_not_link():
    note = row("evt-2-0", "10", "USD", 5, account_key="", account="")
    charge = row("statement:a", "10.00", "USD", 5, origin="statement", account_id="card", status="bank")
    groups = same_purchase.Groups([note, charge], same_purchase.Known())
    assert not groups.links
    statement_twins.mark(groups, {})
    assert sum(r.get("asks") == "pair" for r in (note, charge)) == 1


def test_commission_is_not_cash():
    assert not own_accounts.withdrawn("Комиссия за снятие наличных в ATM")


def test_bank_auto_is_not_an_owner():
    generated = {"id": "evt-1-0", "kind": "expense", "by": "bank", "account_key": MINE, "account": "BIDV",
                 "payer": "self", "account_owner": "self", "archived": False}
    assert MINE not in own_accounts.read([generated]).own


@pytest.mark.asyncio
async def test_inactive_prior_events_on_start(sqlite_db, monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    monkeypatch.setattr(letter_post, "_now", lambda: datetime(2026, 1, 4))
    await own()
    original = ledger.Record(rev=0, day="2026-01-03", kind="expense", account="BIDV", amount="500",
                             currency="VND", title="Old", payer="unknown", account_owner="unknown")
    await st.edit(ledger.STORE, "old", 0, {**original.clean(), "source": "Fixture", "account_key": MINE})
    before = await st.rows(ledger.STORE)
    initial = ledger.dashboard(before, "2026-01")
    ident = await _letter("old", card(), CARD, SENT)
    async with get_session() as db:
        old = await db.get(EventRow, ident)
        old.received_at = SENT
    assert await letter_post.tick() == 0
    monkeypatch.setattr(letter_post, "_now", lambda: datetime(2026, 1, 8))
    assert await letter_post.tick() == 0 and await letter_post.since() == datetime(2026, 1, 4)
    after = await st.rows(ledger.STORE)
    assert after == before and ledger.dashboard(after, "2026-01") == initial
    assert ledger.foreign(next(r for r in after if r["id"] == "old"))
    rows = [row("evt-1-0", "10", "USD", 5), row("statement:a", "10", "USD", 5, origin="statement", account_id="card")]
    assert not same_purchase.Groups(rows, same_purchase.Known(active_day="2026-12-06")).silent()


@pytest.mark.asyncio
async def test_changed_owner_is_rechecked_before_cross_project_write(sqlite_db, monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    monkeypatch.setattr(letter_post, "_now", lambda: datetime(2026, 1, 1))
    await own()
    started = await letter_post.since()
    ident = await _letter("cross", card(), CARD, SENT)
    async with get_session() as db:
        event = await db.get(EventRow, ident)
        event.project = "other"
    book = await st.rows(ledger.STORE)
    items = await letter_post._letters("2026-01", book, started)
    assert len(items) == 1
    await st.edit(ledger.STORE, book[0]["id"], 1, {**book[0], "archived": True})
    assert await letter_post._write(items, own_accounts.read(book), started) == 0
    assert await letter_post.tick() == 0 and len(await st.rows(ledger.STORE)) == 1


@pytest.mark.asyncio
async def test_account_answer_does_not_rewrite_archived_or_change_explicit_foreign_payer(sqlite_db):
    base = {"account_key": MINE, "account_owner": "unknown", "payer": "unknown", "kind": "expense", "archived": False}
    for key, changes in (("pending", {}), ("archive", {"archived": True}), ("paidbyother", {"payer": "other"})):
        await st.edit(ledger.STORE, key, 0, {**base, **changes})
    decision = accounts_api.Answer(id="pending", rev=1, mine=True)
    await accounts_api.answer_account(decision)
    assert (await st.require(ledger.STORE, "pending"))["account_owner"] == "self"
    assert (await st.require(ledger.STORE, "archive"))["rev"] == 1
    assert (await st.require(ledger.STORE, "paidbyother"))["payer"] == "other"
    await accounts_api.answer_account(accounts_api.Answer(id="pending", rev=2, mine=None))
    assert (await st.require(ledger.STORE, "pending"))["account_owner"] == "unknown"
