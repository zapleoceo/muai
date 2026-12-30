"""F8: что уходит Брокеру. Синтетика с «закладками»: текст в чеках, описании операции и условиях обязательства,
и несвязанное событие той же суммы и времени из другого источника. Модель видит тексты операции, обязательства и
чеков, уже связанных с текущей операцией; несвязанные события и их тексты в запрос к Брокеру не попадают."""
import json
from decimal import Decimal

import pytest
from dashboard.console.financier import suggestions
from financier_support import (
    F5_DDL,
    PLAN_DDL,
    PLAN_ITEM,
    FakeF7,
    create_tables,
    ddl,
    fake_f5,
    install,
    seed_ledger,
    sql,
)
from test_financier_engine import _events, _tick, broker  # noqa: F401 — фикстура

pytestmark = pytest.mark.asyncio
STRANGER = 777001  # событие той же суммы и времени из другого источника: связи с операцией нет
LINKED = 555001   # чек, связанный владельцем с операцией 2
UNLINKED = ("ЗАКЛАДКА-ЧЕК", "ЗАКЛАДКА-ЧУЖОЙ", str(STRANGER))
GIVEN = ("ТЕКСТ-ОПИСАНИЕ", "ТЕКСТ-УСЛОВИЯ", "ТЕКСТ-СВЯЗАННОГО-ЧЕКА")


async def _scene(db, monkeypatch):
    await seed_ledger(db)
    await ddl(db, PLAN_DDL + F5_DDL)
    await create_tables()
    await sql(db, "UPDATE event_money SET excerpt = 'ЗАКЛАДКА-ЧЕК'")
    await sql(db, "UPDATE fin_transactions SET description = 'ТЕКСТ-ОПИСАНИЕ'")
    await sql(db, "DELETE FROM event_money WHERE event_id = 77")  # у операции 1 остаётся один кандидат — чужой
    await sql(db, f"INSERT INTO events (id, triage_status) VALUES ({STRANGER}, 'done'), ({LINKED}, 'done')")
    await sql(db, f"INSERT INTO event_money VALUES (10, {STRANGER}, 500, 'USD', '2026-12-19 11:00:00', 'attachment',"
                  " 'ЗАКЛАДКА-ЧУЖОЙ'), (11, 555001, 20, 'USD', '2026-12-19 10:00:00', 'media', 'ТЕКСТ-СВЯЗАННОГО-ЧЕКА')")
    await sql(db, f"INSERT INTO fin_tx_links VALUES (2, {LINKED}, 'receipt', 1, 'owner')")
    f7 = FakeF7(feed=[{**PLAN_ITEM, "amount": Decimal("999")}])  # плана-кандидата нет — модель зовётся
    module = f7.module()
    real_list = module.list_obligations

    async def with_terms(refs, direction):
        return [{**o, "terms": "ТЕКСТ-УСЛОВИЯ"} for o in await real_list(refs, direction)]

    module.list_obligations = with_terms
    f7.module = lambda: module
    install(monkeypatch, f7, fake_f5())


async def test_only_linked_receipts_reach_broker(sqlite_db, monkeypatch, broker):  # noqa: F811
    await _scene(sqlite_db, monkeypatch)
    script = [{"tool": "vera.event", "args": {"event_id": STRANGER}}, {"tool": "vera.receipts", "args": {}},
              {"tool": "tx.search", "args": {"days": 3}}, {"tool": "obligation.find", "args": {}},
              {"tool": "tx.get", "args": {}}, {"done": {"summary": "ok"}}]
    broker.replies = [json.dumps(step) for step in script * 2]
    await _tick(30, intake=True)
    sent = broker.posts
    assert len(sent) == 12 and {row["state"] for row in await _events()} == {"done"}, "модель зовётся для обеих операций"
    assert all(call["queue"] == "agent.office.finance" and call["key_tier"] == "subscription" for call in sent)
    # то, что служба кладёт в запрос (без эха собственных запросов модели)
    payload = json.dumps([m for call in sent for m in call["messages"] if m["role"] != "assistant"],
                         ensure_ascii=False)
    for mark in (*UNLINKED, "attachment"):
        assert mark not in payload  # ни текста, ни номера несвязанного события той же суммы
    for mark in GIVEN:
        assert mark in payload  # тексты банка, связанного чека и условий модель видит целиком
    assert "hub_tools" not in payload and "hub_call" not in payload
    assert "максимум" not in payload and "Без done результат отбрасывается" in payload
    assert "not_linked" in payload
    assert str(LINKED) in payload  # связанный владельцем чек: id, сумма, дата, источник и текст
    # кандидат той же суммы при этом остаётся предложением владельцу, а не уходит модели
    links = [r for r in await suggestions.open_list() if r["kind"] == "event_link"]
    assert [(r["tx_id"], r["target_id"]) for r in links] == [(1, STRANGER)]
