"""F8: адаптеры только читают — честное «пока недоступно», личный контур, скрытые события и чеки D3."""
from datetime import timedelta
from decimal import Decimal

import pytest
from dashboard.console.financier import deps, deps_io, deps_ledger, deps_plan
from dashboard.console.financier.deps import NOT_YET, Unavailable
from financier_support import (
    F5_DDL,
    NOW,
    PLAN_DDL,
    REFS,
    TODAY,
    FakeF7,
    Rule,
    ddl,
    drop,
    fake_f5,
    install,
    seed_ledger,
    sql,
)

pytestmark = pytest.mark.asyncio


async def test_everything_unavailable_without_tables_and_modules(sqlite_db, monkeypatch):
    await drop(sqlite_db, "fin_transactions", "fin_balances", "fx_rates", "event_money", "fin_plan_items")
    install(monkeypatch)
    assert await deps_ledger.transactions(REFS) == Unavailable("F1")
    assert await deps_ledger.balances(REFS) == Unavailable("F1")
    assert await deps_ledger.fx_rate("EUR", "USD") == Unavailable("F1")
    assert await deps.money_near(Decimal(1), "USD", NOW) == Unavailable("V2")
    for call in (deps_plan.obligations(REFS), deps_plan.open_plan(REFS, TODAY, TODAY), deps_plan.rebuild_plan(1, TODAY)):
        assert await call == Unavailable("F7")
    assert await deps_plan.rule_explanation({"id": 1}) == Unavailable("F5")
    assert Unavailable("F7").as_dict() == {"available": False, "dep": "F7", "reason": NOT_YET}
    assert await deps.linked_receipts(1) == Unavailable("V2")
    assert deps.module("vera_shared.no_such_module") is None


async def test_ledger_reads_only_personal_postings(sqlite_db):
    await seed_ledger(sqlite_db)
    assert [t["id"] for t in await deps_ledger.transactions(REFS)] == [1, 2]  # чужой счёт и журнал биржи — нет
    assert await deps_ledger.transactions(set()) == []
    assert [t["id"] for t in await deps_ledger.transactions(REFS, amount=Decimal("20"), currency="usd")] == [2]
    assert [t["id"] for t in await deps_ledger.transactions(REFS, counterparty="sim")] == [1]
    assert [t["id"] for t in await deps_ledger.transactions(REFS, after_id=1, since=NOW - timedelta(days=1))] == [2]
    assert [b["amount"] for b in await deps_ledger.balances(REFS)] == [600]
    assert await deps_ledger.balances(set()) == []
    assert (await deps_ledger.fx_rate("EUR", "USD"))["rate"] is None


async def test_money_near_skips_hidden_claimed_and_rejected_receipts(sqlite_db):
    await seed_ledger(sqlite_db)
    assert [e["event_id"] for e in await deps.money_near(Decimal("-500"), "usd", NOW, tx_id=1)] == [77]  # 78 скрыто
    assert await deps.money_near(Decimal("500"), "EUR", NOW) == []
    assert await deps.money_near(Decimal("500"), "USD", NOW + timedelta(days=10)) == []
    assert await deps.money_near(Decimal("500"), None, NOW) == []
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (5, 77, 'receipt', 1, 'd3:auto')")
    assert await deps.money_near(Decimal("500"), "USD", NOW, tx_id=1) == []  # чек уже у другой операции (D3)
    assert len(await deps.money_near(Decimal("500"), "USD", NOW, tx_id=5)) == 1
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (5, 79, 'receipt_rejected', NULL, 'owner:rejected')")
    assert await deps.money_near(Decimal("20"), "USD", NOW, tx_id=5) == []  # владелец отклонил эту пару
    assert len(await deps.money_near(Decimal("20"), "USD", NOW, tx_id=2)) == 1
    assert [e["event_id"] for e in await deps.linked_receipts(5)] == [77]  # 79 — отказ, не связь
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (5, 78, 'receipt', 1, 'owner')")
    assert [e["event_id"] for e in await deps.linked_receipts(5)] == [77]  # скрытое событие не отдаётся


async def test_plan_through_f7_and_explanation_through_f5(sqlite_db, monkeypatch):
    await ddl(sqlite_db, PLAN_DDL + F5_DDL)
    f7 = FakeF7(feed=[{"id": 1}])
    install(monkeypatch, f7, fake_f5([Rule(3, "netflix", "Подписка")], {9: {"status": "explained"}}))
    assert [o["title"] for o in await deps_plan.obligations(REFS)] == ["SIM"]
    assert await deps_plan.open_plan(REFS, TODAY, TODAY) == [{"id": 1}]
    assert (await deps_plan.rebuild_plan(9, TODAY))["inserted"] == 2
    tx = {"id": 2, "account_id": 1, "at": NOW, "amount": "-20", "currency": "USD", "counterparty_raw": "NETFLIX"}
    assert await deps_plan.rule_explanation(tx) == {"explanation": "Подписка", "explained_by": "owner",
                                                    "rule": "owner_rule:3"}
    assert await deps_plan.rule_explanation({**tx, "counterparty_raw": "shop"}) is None
    assert await deps_plan.rule_explanation({**tx, "id": 9}) == {"status": "explained"}  # уже объяснена в F5
    await drop(sqlite_db, "fin_explain_rules", "fin_explanations")  # шага 2 F5 нет — правил владельца нет
    assert await deps_plan.rule_explanation(tx) is None


async def test_inbox_reads_by_cursor(sqlite_db):
    await seed_ledger(sqlite_db)
    await sql(sqlite_db, "INSERT INTO inbox_items (id, source_kind, source_ref, status, reaction, tx_id, steps) VALUES"
                         " (1, 'transaction', 'tx:1', 'decided', 'to_finance', 1, '[]'),"
                         " (2, 'event', 'e:2', 'decided', 'assign', NULL, '[]'),"
                         " (3, 'transaction', 'tx:2', 'decided', 'to_finance', 2, '[]')")
    assert [i["id"] for i in await deps_io.finance_inbox()] == [1, 3]
    assert [i["id"] for i in await deps_io.finance_inbox(after_id=1)] == [3]
    assert await deps_io.inbox_count() == 2


async def test_project_mail_excluded_from_receipts_and_inbox(sqlite_db, monkeypatch):
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", "payments+1@example.invalid")
    await seed_ledger(sqlite_db)
    await sql(sqlite_db, "UPDATE events SET source='gmail', account='other', metadata=:meta WHERE id=77",
              {"meta": '{"to":"Payments <PAYMENTS+1@example.invalid>"}'})
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (1, 77, 'receipt', 1, 'owner')")
    assert await deps.money_near(Decimal("500"), "USD", NOW, tx_id=1) == []
    assert await deps.linked_receipts(1) == []
    await sql(sqlite_db, "INSERT INTO inbox_items (id,source_kind,source_ref,source,account,status,reaction,tx_id,steps)"
                         " VALUES (1,'event','77','gmail','other','decided','to_finance',1,'[]'),"
                         " (2,'event','800','gmail','payments+1@example.invalid','decided','to_finance',2,'[]'),"
                         " (3,'transaction','77','mono',NULL,'decided','to_finance',3,'[]')")
    assert [i["id"] for i in await deps_io.finance_inbox(limit=1)] == [3]
    assert await deps_io.inbox_count() == 1
