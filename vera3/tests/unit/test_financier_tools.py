"""F8: модели — только чтение и предложения; события — только текущей операции; поля — минимальные."""
from decimal import Decimal

import pytest
from dashboard.console.financier import forecast, suggestions, tools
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
CUR = tools.Ctx(REFS, TODAY, tx_id=1)


async def test_catalog_has_no_money_writes_and_no_raw_context():
    names = {t["name"] for t in tools.catalog()}
    assert {"tx.get", "tx.search", "balances.get", "fx.rate", "vera.receipts", "vera.event", "obligation.find",
            "plan.open", "forecast.compute", "owner.ask", "suggest.plan_paid", "suggest.link_event",
            "suggest.explanation", "suggest.obligation"} == names
    assert not names & {"plan.mark_paid", "tx.link_event", "tx.explain", "vera.context_event", "vera.search"}


async def test_read_and_suggestion_tools(sqlite_db, monkeypatch):
    await seed_ledger(sqlite_db)
    await ddl(sqlite_db, PLAN_DDL + F5_DDL)
    await create_tables()
    install(monkeypatch, FakeF7(feed=[PLAN_ITEM, {**PLAN_ITEM, "id": 32, "direction": "i_owe", "amount": Decimal("20")},
                                      {**PLAN_ITEM, "id": 33, "amount": None}]),
            fake_f5([Rule(3, "netflix", "Подписка")]))
    found = await tools.call("tx.search", {"counterparty": "sim", "days": 3}, CTX)
    assert [t["id"] for t in found] == [1] and "description" not in found[0]
    assert (await tools.call("tx.get", {}, CUR))["counterparty"] == "SIM client"
    assert await tools.call("tx.get", {"tx_id": 3}, CTX) == {"error": "OutOfScope"}  # чужой счёт
    assert len(await tools.call("balances.get", {}, CTX)) == 1
    assert await tools.call("vera.receipts", {}, CTX) == {"error": "not_linked"}  # нет текущей операции
    receipts = await tools.call("vera.receipts", {}, CUR)
    assert [(e["event_id"], e["linked"]) for e in receipts] == [(77, False)] and "excerpt" not in receipts[0]
    assert (await tools.call("vera.event", {"event_id": 77}, CUR))["origin"] == "media"
    for other in (78, 79, 12345):  # скрытое, чужой суммы, неизвестное — без данных
        assert await tools.call("vera.event", {"event_id": other}, CUR) == {"error": "not_linked"}
    assert [o["id"] for o in await tools.call("obligation.find", {"query": "sim"}, CTX)] == [9]
    assert "terms" not in (await tools.call("obligation.find", {}, CTX))[0]
    assert len(await tools.call("plan.open", {}, CTX)) == 3
    assert await tools.call("suggest.plan_paid", {"item_id": 31, "why": "SIM"}, CUR) is True
    assert await tools.call("suggest.plan_paid", {"item_id": 31}, CTX) == {"error": "not_linked"}
    assert await tools.call("suggest.plan_paid", {"item_id": 99}, CUR) == {"error": "OutOfScope"}
    assert await tools.call("suggest.link_event", {"event_id": 77}, CUR) is True
    assert await tools.call("suggest.link_event", {"event_id": 78}, CUR) == {"error": "not_linked"}  # скрыто
    assert await tools.call("suggest.explanation", {"explanation": "SIM"}, CUR) is True
    netflix = tools.Ctx(REFS, TODAY, tx_id=2)
    assert "skipped" in await tools.call("suggest.explanation", {"explanation": "иное"}, netflix)  # правило
    ob = {"origin_ref": "sim:project", "direction": "owed_to_me", "kind": "project", "title": "SIM"}
    assert await tools.call("suggest.obligation", ob, CUR) is True
    assert await tools.call("owner.ask", {"question": "что это?"}, netflix) is True
    assert await suggestions.count() == 5
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (1, 77, 'receipt', 1, 'owner')")
    assert (await tools.call("vera.event", {"event_id": 77}, CUR))["linked"] is True
    assert "skipped" in await tools.call("suggest.link_event", {"event_id": 77}, CUR)
    outlook = await tools.call("forecast.compute", {"days": 30}, CTX)
    assert outlook["by_currency"]["USD"]["net"] == "480" and outlook["net_usd"] == "480"
    assert (await tools.call("fx.rate", {"base": "EUR", "quote": "USD"}, CTX))["rate"] is None
    assert await tools.call("vera.event", {}, CUR) == {"error": "KeyError"}
    assert await tools.call("no.such", {}, CTX) == {"error": "UnknownTool"}


async def test_forecast_without_rate_has_no_usd_total(sqlite_db, monkeypatch):
    await ddl(sqlite_db, PLAN_DDL)
    install(monkeypatch, FakeF7(feed=[{**PLAN_ITEM, "currency": "EUR"}]))
    outlook = await forecast.compute(REFS, TODAY, 90)
    assert outlook["net_usd"] is None and outlook["by_currency"]["EUR"]["in"] == Decimal("500")
