"""F8: инструменты Финансиста по описанию — каждый отвечает данными или честным «пока недоступно»."""
from decimal import Decimal

import pytest
from dashboard.console.financier import forecast, tools
from dashboard.console.financier.deps import NOT_YET
from financier_support import (
    PLAN_DDL,
    PLAN_ITEM,
    REFS,
    TODAY,
    FakeF7,
    ddl,
    fake_f5,
    install,
    seed_ledger,
)

pytestmark = pytest.mark.asyncio
CTX = tools.Ctx(REFS, TODAY)


async def test_catalog_lists_spec_tools():
    names = {t["name"] for t in tools.catalog()}
    assert {"tx.search", "tx.get", "balances.get", "fx.rate", "vera.context_transaction", "vera.context_event",
            "vera.entity", "obligation.find", "obligation.upsert", "plan.rebuild", "plan.mark_paid", "tx.explain",
            "tx.link_event", "forecast.compute", "inbox.close", "inbox.note", "owner.ask"} <= names


async def test_tools_over_ledger_and_plan(sqlite_db, monkeypatch):
    await seed_ledger(sqlite_db)
    await ddl(sqlite_db, PLAN_DDL)
    f7 = FakeF7(feed=[PLAN_ITEM, {**PLAN_ITEM, "id": 32, "direction": "i_owe", "amount": Decimal("20")},
                      {**PLAN_ITEM, "id": 33, "amount": None}], calls=[])
    install(monkeypatch, f7, fake_f5({}))
    monkeypatch.delenv("INTERNAL_SECRET", raising=False)
    found = await tools.call("tx.search", {"counterparty": "sim", "days": 3}, CTX)
    assert [t["id"] for t in found] == [1]
    assert (await tools.call("tx.get", {"tx_id": 2}, CTX))["id"] == 2
    assert await tools.call("tx.get", {"tx_id": 3}, CTX) is None  # чужой счёт
    assert len(await tools.call("balances.get", {}, CTX)) == 1
    near = await tools.call("vera.money_near", {"amount": 500, "currency": "USD", "at": "2026-12-19T09:00:00"}, CTX)
    assert near[0]["event_id"] == 77
    assert (await tools.call("tx.link_event", {"tx_id": 1, "event_id": 77}, CTX)) is True
    assert [o["id"] for o in await tools.call("obligation.find", {"query": "500 в месяц"}, CTX)] == [9]
    assert await tools.call("obligation.find", {"query": "нет такого"}, CTX) == []
    upsert = {"direction": "owed_to_me", "kind": "project", "title": "SIM", "currency": "USD",
              "total_amount": "6000", "origin_ref": "sim:project", "event_id": 77, "excerpt": "по 500 в месяц"}
    assert (await tools.call("obligation.upsert", upsert, CTX))["id"] == 9
    assert (await tools.call("plan.rebuild", {"obligation_id": 9}, CTX))["inserted"] == 2
    assert await tools.call("plan.mark_paid", {"item_id": 31, "tx_id": 1, "amount": 500}, CTX) is True
    assert await tools.call("tx.explain", {"tx_id": 1, "explanation": "SIM"}, CTX) is True
    assert await tools.call("owner.ask", {"tx_id": 2, "question": "что это?"}, CTX) is True
    outlook = await tools.call("forecast.compute", {"days": 30}, CTX)
    assert outlook["by_currency"]["USD"]["net"] == "480" and outlook["net_usd"] == "480"
    assert (await tools.call("fx.rate", {"base": "EUR", "quote": "USD"}, CTX))["rate"] is None  # курсов нет
    for name in ("vera.context_transaction", "vera.context_event", "vera.entity"):
        answer = await tools.call(name, {"event_id": 1, "base": "EUR", "quote": "USD", "amount": 1}, CTX)
        assert answer["available"] is False
    assert (await tools.call("vera.entity", {}, CTX))["reason"] == NOT_YET
    assert (await tools.call("inbox.close", {"item_id": 1, "result": "x"}, CTX)) is False
    assert (await tools.call("inbox.note", {"item_id": 1, "note": "x"}, CTX)) is False
    assert "аргументы" in (await tools.call("tx.get", {}, CTX))["error"]


async def test_forecast_without_rate_has_no_usd_total(sqlite_db, monkeypatch):
    await ddl(sqlite_db, PLAN_DDL)
    install(monkeypatch, FakeF7(feed=[{**PLAN_ITEM, "currency": "EUR"}], calls=[]))
    outlook = await forecast.compute(REFS, TODAY, 90)
    assert outlook["net_usd"] is None and outlook["by_currency"]["EUR"]["in"] == Decimal("500")
