"""F8: модели отданы только чтение и предложения; контур проверяется при записи; ошибка — только тип."""
from decimal import Decimal

import pytest
from dashboard.console.financier import forecast, suggestions, tools
from dashboard.console.financier.deps import NOT_YET
from financier_support import (
    F5_DDL,
    PLAN_DDL,
    PLAN_ITEM,
    REFS,
    TODAY,
    FakeF7,
    Rule,
    create_tables,
    ddl,
    fake_f5,
    install,
    seed_ledger,
    sql,
)

pytestmark = pytest.mark.asyncio
CTX = tools.Ctx(REFS, TODAY)


async def test_catalog_has_no_money_writes():
    names = {t["name"] for t in tools.catalog()}
    assert {"tx.search", "tx.get", "balances.get", "fx.rate", "vera.context_transaction", "vera.context_event",
            "vera.entity", "obligation.find", "forecast.compute", "owner.ask", "suggest.plan_paid",
            "suggest.link_event", "suggest.explanation", "suggest.obligation"} <= names
    assert not names & {"plan.mark_paid", "tx.link_event", "tx.explain", "obligation.upsert", "inbox.close"}


async def test_read_and_suggestion_tools(sqlite_db, monkeypatch):
    await seed_ledger(sqlite_db)
    await ddl(sqlite_db, PLAN_DDL + F5_DDL)
    await create_tables()
    install(monkeypatch, FakeF7(feed=[PLAN_ITEM, {**PLAN_ITEM, "id": 32, "direction": "i_owe", "amount": Decimal("20")},
                                      {**PLAN_ITEM, "id": 33, "amount": None}]),
            fake_f5([Rule(3, "netflix", "Подписка")]))
    monkeypatch.delenv("INTERNAL_SECRET", raising=False)
    assert [t["id"] for t in await tools.call("tx.search", {"counterparty": "sim", "days": 3}, CTX)] == [1]
    assert (await tools.call("tx.get", {"tx_id": 2}, CTX))["id"] == 2
    assert await tools.call("tx.get", {"tx_id": 3}, CTX) == {"error": "OutOfScope"}  # чужой счёт
    assert len(await tools.call("balances.get", {}, CTX)) == 1
    assert [e["event_id"] for e in await tools.call("vera.money_near", {"tx_id": 1}, CTX)] == [77]
    assert [o["id"] for o in await tools.call("obligation.find", {"query": "500 в месяц"}, CTX)] == [9]
    assert await tools.call("obligation.find", {"query": "нет такого"}, CTX) == []
    assert len(await tools.call("plan.open", {}, CTX)) == 3
    assert await tools.call("suggest.plan_paid", {"tx_id": 1, "item_id": 31, "why": "SIM"}, CTX) is True
    assert await tools.call("suggest.plan_paid", {"tx_id": 3, "item_id": 31}, CTX) == {"error": "OutOfScope"}
    assert await tools.call("suggest.plan_paid", {"tx_id": 1, "item_id": 99}, CTX) == {"error": "OutOfScope"}
    assert await tools.call("suggest.link_event", {"tx_id": 1, "event_id": 77}, CTX) is True
    assert await tools.call("suggest.link_event", {"tx_id": 1, "event_id": 78}, CTX) == {"error": "OutOfScope"}  # скрыто
    assert await tools.call("suggest.explanation", {"tx_id": 1, "explanation": "SIM"}, CTX) is True
    assert "skipped" in await tools.call("suggest.explanation", {"tx_id": 2, "explanation": "иное"}, CTX)  # правило
    ob = {"origin_ref": "sim:project", "direction": "owed_to_me", "kind": "project", "title": "SIM", "event_id": 77}
    assert await tools.call("suggest.obligation", ob, CTX) is True
    assert await tools.call("owner.ask", {"tx_id": 2, "question": "что это?"}, CTX) is True
    assert await suggestions.count() == 5
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]
    outlook = await tools.call("forecast.compute", {"days": 30}, CTX)
    assert outlook["by_currency"]["USD"]["net"] == "480" and outlook["net_usd"] == "480"
    assert (await tools.call("fx.rate", {"base": "EUR", "quote": "USD"}, CTX))["rate"] is None
    for name in ("vera.context_transaction", "vera.context_event", "vera.entity"):
        answer = await tools.call(name, {"event_id": 1, "amount": 1}, CTX)
        assert answer["available"] is False
    assert (await tools.call("vera.entity", {}, CTX))["reason"] == NOT_YET
    assert await tools.call("tx.get", {}, CTX) == {"error": "KeyError"}
    assert await tools.call("no.such", {}, CTX) == {"error": "UnknownTool"}


async def test_forecast_without_rate_has_no_usd_total(sqlite_db, monkeypatch):
    await ddl(sqlite_db, PLAN_DDL)
    install(monkeypatch, FakeF7(feed=[{**PLAN_ITEM, "currency": "EUR"}]))
    outlook = await forecast.compute(REFS, TODAY, 90)
    assert outlook["net_usd"] is None and outlook["by_currency"]["EUR"]["in"] == Decimal("500")
