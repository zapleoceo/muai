"""F8: модель читает, предлагает и записывает вид операции; события — только текущей операции; тексты банка целиком."""
from datetime import timedelta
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


async def test_catalog_has_one_record_tool_and_no_raw_context():
    names = {t["name"] for t in tools.catalog()}
    assert {"tx.get", "tx.search", "balances.get", "fx.rate", "vera.receipts", "vera.event", "obligation.find",
            "plan.open", "forecast.compute", "owner.ask", "tx.record", "suggest.plan_paid", "suggest.explanation",
            "suggest.obligation"} == names
    assert not names & {"plan.mark_paid", "tx.link_event", "tx.explain", "vera.context_event", "vera.search"}


async def test_read_and_suggestion_tools(sqlite_db, monkeypatch):
    await seed_ledger(sqlite_db)
    await ddl(sqlite_db, PLAN_DDL + F5_DDL)
    await create_tables()
    install(monkeypatch, FakeF7(feed=[PLAN_ITEM, {**PLAN_ITEM, "id": 32, "direction": "i_owe", "amount": Decimal("20")},
                                      {**PLAN_ITEM, "id": 33, "amount": None}]),
            fake_f5([Rule(3, "netflix", "Подписка")]))
    found = await tools.call("tx.search", {"counterparty": "sim", "days": 3}, CTX)
    assert [t["id"] for t in found] == [1] and (found[0]["op_type"], found[0]["description"]) == ("statement", None)
    assert (await tools.call("tx.get", {}, CUR))["counterparty"] == "SIM client"
    assert await tools.call("tx.get", {"tx_id": 3}, CTX) == {"error": "OutOfScope"}  # чужой счёт
    assert len(await tools.call("balances.get", {}, CTX)) == 1
    assert await tools.call("vera.receipts", {}, CTX) == {"error": "not_linked"}  # нет текущей операции
    assert await tools.call("vera.receipts", {}, CUR) == []  # кандидат 77 той же суммы — не связь, модели не отдаётся
    for other in (77, 78, 79, 12345):  # кандидат, скрытое, чужой суммы, неизвестное — без данных
        assert await tools.call("vera.event", {"event_id": other}, CUR) == {"error": "not_linked"}
    assert [o["id"] for o in await tools.call("obligation.find", {"query": "sim"}, CTX)] == [9]
    assert (await tools.call("obligation.find", {}, CTX))[0]["terms"] == "500 в месяц"
    assert len(await tools.call("plan.open", {}, CTX)) == 3
    assert await tools.call("suggest.plan_paid", {"item_id": 31, "why": "SIM"}, CUR) is True
    assert await tools.call("suggest.plan_paid", {"item_id": 31}, CTX) == {"error": "not_linked"}
    assert await tools.call("suggest.plan_paid", {"item_id": 99}, CUR) == {"error": "OutOfScope"}
    assert await tools.call("suggest.explanation", {"explanation": "SIM"}, CUR) is True
    netflix = tools.Ctx(REFS, TODAY, tx_id=2)
    assert "skipped" in await tools.call("suggest.explanation", {"explanation": "иное"}, netflix)  # правило
    ob = {"origin_ref": "sim:project", "direction": "owed_to_me", "kind": "project", "title": "SIM"}
    assert await tools.call("suggest.obligation", ob, CUR) is True
    assert await tools.call("owner.ask", {"question": "что это?"}, netflix) is True
    assert await suggestions.count() == 3  # вопрос модели не хранится
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (1, 77, 'receipt', 1, 'owner')")  # связь владельца
    receipts = await tools.call("vera.receipts", {}, CUR)
    assert [(e["event_id"], e["linked"], e["excerpt"]) for e in receipts] == [(77, True, "скрин перевода")]
    assert (await tools.call("vera.event", {"event_id": 77}, CUR))["origin"] == "media"
    outlook = await tools.call("forecast.compute", {"days": 30}, CTX)
    assert outlook["by_currency"]["USD"]["net"] == "480"
    assert outlook["net_usd"] is None and outlook["unpriced_items"] == 1
    assert (await tools.call("fx.rate", {"base": "EUR", "quote": "USD"}, CTX))["rate"] is None
    assert await tools.call("vera.event", {}, CUR) == {"error": "KeyError"}
    assert await tools.call("no.such", {}, CTX) == {"error": "UnknownTool"}


async def test_record_without_the_explanations_switch_is_a_suggestion(sqlite_db, monkeypatch):
    """FINANCE_EXPLAIN=off: вид операции не записывается, владельцу остаётся предложение."""
    monkeypatch.delenv("FINANCE_EXPLAIN", raising=False)
    await seed_ledger(sqlite_db)
    await ddl(sqlite_db, PLAN_DDL + F5_DDL)
    await create_tables()
    install(monkeypatch)
    assert await tools.call("tx.record", {"kind": "income"}, CTX) == {"error": "not_linked"}
    assert await tools.call("tx.record", {"kind": "expense", "category": "Еда"}, CUR) == {"error": "ValueError"}  # приход
    assert await tools.call("tx.record", {"kind": "gift"}, CUR) == {"error": "ValueError"}
    writes = []
    queued = tools.Ctx(REFS, TODAY, tx_id=1, writes=writes)
    assert await tools.call("tx.record", {"kind": "income", "category": " Оплата  проекта "}, queued) is True
    assert [(w["kind"], w["payload"]) for w in writes] == [
        ("explanation", {"explanation": "Оплата проекта", "source": "agent"})]
    assert await suggestions.count() == 0  # движок пишет предложение вместе с итогом разбора
    assert await tools.call("tx.record", {"kind": "income", "category": "Оплата проекта"}, CUR) is True
    (row,) = await suggestions.open_list()
    assert (row["kind"], row["tx_id"], row["payload"]["source"]) == ("explanation", 1, "agent")


async def test_forecast_without_rate_has_no_usd_total(sqlite_db, monkeypatch):
    await ddl(sqlite_db, PLAN_DDL)
    install(monkeypatch, FakeF7(feed=[{**PLAN_ITEM, "currency": "EUR"}]))
    outlook = await forecast.compute(REFS, TODAY, 90)
    assert outlook["net_usd"] is None and outlook["by_currency"]["EUR"]["in"] == Decimal("500")


@pytest.mark.parametrize("stale,approximate", [(False, False), (True, False), (False, True)])
async def test_forecast_dates_and_rate_quality(sqlite_db, monkeypatch, stale, approximate):
    await ddl(sqlite_db, PLAN_DDL)
    install(monkeypatch, FakeF7(feed=[
        PLAN_ITEM,
        {**PLAN_ITEM, "id": 32, "direction": "i_owe", "amount": 20, "due_on": TODAY - timedelta(days=1)},
        {**PLAN_ITEM, "id": 33, "currency": "EUR", "amount": 100, "due_on": None,
         "due_latest": TODAY + timedelta(days=29), "amount_is_estimate": True},
        {**PLAN_ITEM, "id": 34, "amount": 999, "due_on": TODAY + timedelta(days=30)},
    ]))

    async def fx(base, quote):
        assert (base, quote) == ("EUR", "USD")
        return {"rate": "1.2", "stale": stale, "approximate": approximate}

    monkeypatch.setattr(forecast.deps_ledger, "fx_rate", fx)
    outlook = await forecast.compute(REFS, TODAY, 30)
    assert outlook["from"] == TODAY and outlook["through"] == TODAY + timedelta(days=29)
    assert outlook["items"] == 2 and outlook["estimated_items"] == 1 and outlook["unpriced_items"] == 0
    assert outlook["overdue"]["items"] == 1 and outlook["overdue"]["by_currency"]["USD"]["net"] == -20
    assert outlook["by_currency"]["USD"]["net"] == 500 and outlook["by_currency"]["EUR"]["net"] == 100
    assert outlook["missing_rates"] == (["EUR"] if stale or approximate else [])
    assert outlook["net_usd"] == (None if stale or approximate else Decimal(620))
