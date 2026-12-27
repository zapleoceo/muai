"""F8: что уходит Брокеру. Синтетика с «закладками»: текст в чеках, описании операции и условиях обязательства,
и несвязанное событие той же суммы и времени из другого источника. Модель видит только чеки, уже связанные с
текущей операцией; ни одна закладка и ни одно несвязанное событие в запрос к Брокеру не попадает."""
import json
from decimal import Decimal

import pytest
from dashboard.console.financier import agent, passes, suggestions
from dashboard.console.financier.tools import Ctx
from financier_support import (
    F5_DDL,
    NOW,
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
PLANTED = ("ЗАКЛАДКА-ЧЕК", "ЗАКЛАДКА-ОПИСАНИЕ", "ЗАКЛАДКА-УСЛОВИЯ", "ЗАКЛАДКА-ЧУЖОЙ")
STRANGER = 777001  # событие той же суммы и времени из другого источника: связи с операцией нет
LINKED = 555001   # чек, связанный владельцем с операцией 2


async def _scene(db, monkeypatch):
    await seed_ledger(db)
    await ddl(db, PLAN_DDL + F5_DDL)
    await create_tables()
    await sql(db, "UPDATE event_money SET excerpt = 'ЗАКЛАДКА-ЧЕК'")
    await sql(db, "UPDATE fin_transactions SET description = 'ЗАКЛАДКА-ОПИСАНИЕ'")
    await sql(db, "DELETE FROM event_money WHERE event_id = 77")  # у операции 1 остаётся один кандидат — чужой
    await sql(db, f"INSERT INTO events (id, triage_status) VALUES ({STRANGER}, 'done'), ({LINKED}, 'done')")
    await sql(db, f"INSERT INTO event_money VALUES (10, {STRANGER}, 500, 'USD', '2026-12-19 11:00:00', 'attachment',"
                  " 'ЗАКЛАДКА-ЧУЖОЙ'), (11, 555001, 20, 'USD', '2026-12-19 10:00:00', 'media', 'ЗАКЛАДКА-ЧЕК')")
    await sql(db, f"INSERT INTO fin_tx_links VALUES (2, {LINKED}, 'receipt', 1, 'owner')")
    f7 = FakeF7(feed=[{**PLAN_ITEM, "amount": Decimal("999")}])  # плана-кандидата нет — модель зовётся
    module = f7.module()
    real_list = module.list_obligations

    async def with_terms(refs, direction):
        return [{**o, "terms": "ЗАКЛАДКА-УСЛОВИЯ"} for o in await real_list(refs, direction)]

    module.list_obligations = with_terms
    f7.module = lambda: module
    install(monkeypatch, f7, fake_f5())
    monkeypatch.setenv("FINANCIER", "on")


async def test_only_linked_receipts_reach_broker(sqlite_db, monkeypatch):
    await _scene(sqlite_db, monkeypatch)
    monkeypatch.setattr(passes, "utc_naive_now", lambda: NOW)
    script = [{"tool": "vera.event", "args": {"event_id": STRANGER}}, {"tool": "vera.receipts", "args": {}},
              {"tool": "tx.search", "args": {"days": 3}}, {"tool": "obligation.find", "args": {}},
              {"tool": "tx.get", "args": {}}, {"done": {"summary": "ok"}}]
    sent: list[dict] = []

    async def fake_broker(**kwargs):
        sent.append(kwargs)
        return json.dumps(script[(len(sent) - 1) % len(script)]), {"model": "fake"}

    monkeypatch.setattr(agent, "chat_async_via_broker", fake_broker)
    await passes.daily_pass(Ctx(REFS, TODAY), agent.broker_ask("chat:fast", "financier"))
    assert len(sent) == 12, "модель зовётся для обеих операций"
    assert all(call["queue"] == "agent.office.finance" and call["require_queue"] for call in sent)
    # то, что служба кладёт в запрос (без эха собственных запросов модели)
    payload = json.dumps([m for call in sent for m in call["messages"] if m["role"] != "assistant"],
                         ensure_ascii=False)
    for mark in (*PLANTED, str(STRANGER), "attachment"):
        assert mark not in payload  # ни текста, ни несвязанного события той же суммы
    assert "hub_tools" not in payload and "hub_call" not in payload
    assert "максимум 8 шагов" in payload and "Без done результат отбрасывается" in payload
    assert "not_linked" in payload
    assert str(LINKED) in payload  # связанный владельцем чек — структурно (id, сумма, дата, источник)
    # кандидат той же суммы при этом остаётся предложением владельцу, а не уходит модели
    links = [r for r in await suggestions.open_list() if r["kind"] == "event_link"]
    assert [(r["tx_id"], r["target_id"]) for r in links] == [(1, STRANGER)]
