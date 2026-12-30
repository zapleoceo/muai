"""Депозит кафе в итогах месяца: оплата с депозита — расход, пополнение — перевод. Данные вымышленные, без сети."""
from __future__ import annotations

from decimal import Decimal

import pytest
import test_finance_poster as kit
from dashboard.console.finance import (
    calendar_facts,
    ledger,
    overview,
    poster,
    poster_names,
    poster_rows,
    poster_sync,
)
from dashboard.console.studio_team import state as st
from vera_shared.finance.deposit_repo import OP_TYPE, TOPUP

pytestmark = pytest.mark.asyncio
server, cafe = kit.server, kit.cafe
DAY, MONTH = "2026-01-07", "2026-01"
CASH, BANK = "2", "1"  # счета кафе из набора `cafe`: касса и безналичный


def paid(number: str, amount: int) -> dict:
    """Чек, целиком оплаченный с депозита; суммы Poster — в сотых."""
    return {**kit.check(number, amount * 100), "payed_sum": str(amount * 100), "payed_card": "0"}


def deposit(cafe, till: str) -> None:
    """Пополнение на 140 и две оплаты с депозита: 50 и 90."""
    cafe.flows = {"70": [kit.flow("1", "70", 14000, "Test Owner topped up the e-Wallet in cash", till)], "71": [], "80": []}
    cafe.answers[poster.CHECKS] = {"response": [paid("11", 50), paid("12", 90)]}


async def spend(amount: str, title: str) -> None:
    record = ledger.Record(rev=0, kind="expense", currency="VND", amount=amount, title=title, day=DAY, account="Карта банка")
    await st.edit(ledger.STORE, title, 0, {**record.clean(), "source": "Вручную"})


async def month() -> tuple[Decimal, list[dict]]:
    """Расходы месяца тем же расчётом, что у календаря, и строки истории."""
    items = (await overview.read(limit=None))["items"]
    rows = calendar_facts.month_rows(items, [], MONTH)
    return calendar_facts.totals(rows, calendar_facts.FACT)["out"]["VND"], items


async def test_cash_topup_and_two_payments_are_one_expense(sqlite_db, cafe):
    deposit(cafe, CASH)
    await poster_sync.tick()
    spent, items = await month()
    assert spent == 140  # раньше 0: ни пополнение, ни оплаты в расходы не входили
    charges = [r for r in items if r["kind"] == OP_TYPE]
    assert sorted(r["amount"] for r in charges) == ["50", "90"]
    assert {(r["poster_direction"], r["status"], r["sign"]) for r in charges} == {("expense", poster_rows.SPENT, "−")}
    [topup] = [r for r in items if r["kind"] == TOPUP]
    assert (topup["poster_direction"], topup["counterpart"], topup["unpaired"]) == ("transfer", poster_rows.CASH, False)
    assert calendar_facts.state(topup) == calendar_facts.OTHER


async def test_bank_payment_that_funded_the_deposit_is_the_other_half_of_the_transfer(sqlite_db, cafe):
    deposit(cafe, BANK)
    await spend("140", "Перевод в кафе")
    await spend("30", "Обед")
    await poster_sync.tick()
    spent, items = await month()
    assert spent == 170  # 50 + 90 с депозита и обед; списание 140 — половина перевода, иначе вышло бы 310
    assert [r["title"] for r in items if r["origin"] == "ledger"] == ["Обед"]
    [topup] = [r for r in items if r["kind"] == TOPUP]
    assert (topup["counterpart"], topup["unpaired"], topup["funded"]) == ("Карта банка", False, {"title": "Перевод в кафе", "day": DAY})
    assert topup["account"] == poster_names.ACCOUNT and topup["counterpart_id"]


async def test_topup_without_its_bank_side_asks_for_attention(sqlite_db, cafe):
    deposit(cafe, BANK)
    await spend("200", "Перевод в кафе")  # сумма другая: считать это пополнением нельзя
    await poster_sync.tick()
    spent, items = await month()
    assert spent == 340  # расход банка остаётся расходом, пока пара не найдена
    [topup] = [r for r in items if r["kind"] == TOPUP]
    assert (topup["counterpart"], topup["unpaired"]) == ("", True) and "funded" not in topup


async def test_possible_transfer_without_a_pair_stays_in_the_totals():
    row = {"id": "statement:1", "origin": "statement", "kind": "expense", "status": "transfer_hint", "amount": "7", "currency": "USD",
           "movement_day": DAY, "account_owner": "self"}
    assert calendar_facts.state(row) == calendar_facts.FACT
    assert calendar_facts.state({**row, "status": "hold"}) == calendar_facts.OTHER


async def test_pre_activation_cash_sale_is_still_a_reference(sqlite_db, cafe):
    await st.put(*ledger.AUTOSTART, {"day": "2026-01-08"})
    cafe.flows = {"70": [], "71": [], "80": []}
    cafe.answers[poster.CHECKS] = {"response": [kit.check("15", 0, payed_sum="6000", payed_card="0", payed_cash="6000")]}
    await poster_sync.tick()
    items = (await overview.read(limit=None))["items"]
    [sale] = [r for r in items if r["origin"] == "deposit"]
    assert sale["status"] == "reference" and calendar_facts.state(sale) == calendar_facts.OTHER


@pytest.mark.parametrize("written", [False, True])
async def test_order_paid_in_cash_is_an_expense_once(sqlite_db, cafe, written):
    await st.put(*ledger.AUTOSTART, {"day": "2026-01-01"})
    cafe.flows = {"70": [], "71": [], "80": []}
    order = {**kit.check("15", 0), "payed_sum": "6000", "payed_card": "0", "payed_cash": "6000"}
    cafe.answers[poster.CHECKS] = {"response": [order]}
    if written:
        record = ledger.Record(rev=0, kind="expense", currency="VND", amount="60", title="Ужин", day=DAY, account=poster_rows.CASH)
        await st.edit(ledger.STORE, "dinner", 0, {**record.clean(), "source": "Вручную"})
    await poster_sync.tick()
    spent, items = await month()
    [row] = [r for r in items if r["origin"] == "deposit"]
    assert spent == 60 and (row["account"], row["poster_direction"]) == (poster_rows.CASH, "expense")
    assert row["status"] == ("reference" if written else poster_rows.SPENT)
