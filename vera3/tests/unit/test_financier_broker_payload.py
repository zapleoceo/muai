"""F8: что уходит Брокеру. Синтетика с «закладками» в тексте чеков, описании операции и условиях
обязательства: ни одна закладка не попадает в запрос модели; событие без связи с текущей операцией — not_linked."""
import json
from decimal import Decimal

import pytest
from dashboard.console.financier import agent, passes
from dashboard.console.financier.tools import Ctx
from financier_support import (
    F5_DDL,
    PLAN_DDL,
    PLAN_ITEM,
    REFS,
    TODAY,
    FakeF7,
    create_tables,
    ddl,
    fake_f5,
    install,
    seed_ledger,
    sql,
)

pytestmark = pytest.mark.asyncio
PLANTED = ("ЗАКЛАДКА-ЧЕК", "ЗАКЛАДКА-ОПИСАНИЕ", "ЗАКЛАДКА-УСЛОВИЯ", "ЗАКЛАДКА-ЧУЖОЙ-ЧЕК")


async def test_no_context_text_reaches_broker(sqlite_db, monkeypatch):
    await seed_ledger(sqlite_db)
    await ddl(sqlite_db, PLAN_DDL + F5_DDL)
    await create_tables()
    await sql(sqlite_db, "UPDATE event_money SET excerpt = 'ЗАКЛАДКА-ЧЕК'")
    await sql(sqlite_db, "UPDATE fin_transactions SET description = 'ЗАКЛАДКА-ОПИСАНИЕ'")
    await sql(sqlite_db, "INSERT INTO events VALUES (90, 'done')")
    await sql(sqlite_db, "INSERT INTO event_money VALUES (9, 90, 7, 'USD', '2026-12-19 10:00:00', 'attachment',"
                         " 'ЗАКЛАДКА-ЧУЖОЙ-ЧЕК')")  # событие другой суммы: с операциями не связано
    f7 = FakeF7(feed=[{**PLAN_ITEM, "amount": Decimal("999")}])  # плана-кандидата нет — модель зовётся
    module = f7.module()
    real_list = module.list_obligations

    async def with_terms(refs, direction):
        return [{**o, "terms": "ЗАКЛАДКА-УСЛОВИЯ"} for o in await real_list(refs, direction)]

    module.list_obligations = with_terms
    f7.module = lambda: module
    install(monkeypatch, f7, fake_f5())
    monkeypatch.setenv("FINANCIER", "on")
    script = [{"tool": "vera.event", "args": {"event_id": 90}}, {"tool": "vera.receipts", "args": {}},
              {"tool": "tx.search", "args": {"days": 3}}, {"tool": "obligation.find", "args": {}},
              {"tool": "tx.get", "args": {}}, {"done": {"summary": "ok"}}]
    sent: list[dict] = []

    async def fake_broker(**kwargs):
        sent.append(kwargs)
        return json.dumps(script[(len(sent) - 1) % len(script)]), {"model": "fake"}

    monkeypatch.setattr(agent, "chat_async_via_broker", fake_broker)
    await passes.daily_pass(Ctx(REFS, TODAY), agent.broker_ask("chat:fast", "financier"))
    assert sent, "модель должна была быть вызвана"
    assert all(call["queue"] is None for call in sent)
    payload = json.dumps([call["messages"] for call in sent], ensure_ascii=False)
    for mark in PLANTED:
        assert mark not in payload
    assert "not_linked" in payload  # чужое событие — без данных
    assert "media" in payload  # свой чек 77 — структурно: источник, сумма, дата
