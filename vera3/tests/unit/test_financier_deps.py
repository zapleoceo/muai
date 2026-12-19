"""F8: адаптеры к соседним частям — честное «пока недоступно» без таблиц и модулей, личный контур, идемпотентность."""
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from dashboard.console.financier import deps, deps_io, deps_ledger, deps_plan
from dashboard.console.financier.deps import NOT_YET, Unavailable
from financier_support import (
    NOW,
    PLAN_DDL,
    REFS,
    TODAY,
    FakeF7,
    ddl,
    drop,
    fake_f5,
    install,
    seed_ledger,
)
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


async def test_everything_unavailable_without_tables_and_modules(sqlite_db, monkeypatch):
    await drop(sqlite_db, "fin_transactions", "fin_balances", "fin_tx_links", "fx_rates", "event_money",
               "fin_plan_items", "fin_explanations", "financier_runs")
    monkeypatch.delenv("INTERNAL_SECRET", raising=False)
    assert await deps_ledger.transactions(REFS) == Unavailable("F1")
    assert await deps_ledger.balances(REFS) == Unavailable("F1")
    assert await deps_ledger.link_event(1, 2, "money", 0.5) == Unavailable("F1")
    assert await deps_ledger.fx_rate("EUR", "USD") == Unavailable("F1")
    assert await deps.money_near(Decimal(1), "USD", NOW) == Unavailable("V2")
    for call in (deps_plan.obligations(REFS), deps_plan.open_plan(REFS, TODAY, TODAY),
                 deps_plan.rebuild_plan(1, TODAY), deps_plan.mark_paid(1, 1, Decimal(1)),
                 deps_plan.upsert_obligation({}, REFS), deps_plan.mark_overdue(TODAY)):
        assert await call == Unavailable("F7")
    for call in (deps_plan.run_rules(REFS), deps_plan.explanation_of(1),
                 deps_plan.save_explanation(1, "explained", "x", 0.5)):
        assert await call == Unavailable("F5")
    assert Unavailable("F7").as_dict() == {"available": False, "dep": "F7", "reason": NOT_YET}
    assert await deps_io.vera_post("/context/event", {}) == Unavailable("V1", "INTERNAL_SECRET не задан")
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
    assert await deps_ledger.link_event(1, 77, "money", 0.6) is True
    assert await deps_ledger.link_event(1, 77, "money", 0.6) is False  # повтор ничего не меняет


async def test_money_near_by_amount_currency_and_time(sqlite_db):
    await seed_ledger(sqlite_db)
    assert [e["event_id"] for e in await deps.money_near(Decimal("-500"), "usd", NOW)] == [77]
    assert await deps.money_near(Decimal("500"), "EUR", NOW) == []
    assert await deps.money_near(Decimal("500"), "USD", NOW + timedelta(days=10)) == []
    assert await deps.money_near(Decimal("500"), None, NOW) == []


async def test_plan_and_explanations_through_dependency_modules(sqlite_db, monkeypatch):
    await ddl(sqlite_db, PLAN_DDL)
    f7 = FakeF7(feed=[{"id": 1}], calls=[])
    install(monkeypatch, f7, fake_f5({5: {"status": "explained"}}))
    assert [o["title"] for o in await deps_plan.obligations(REFS)] == ["SIM"]
    assert await deps_plan.open_plan(REFS, TODAY, TODAY) == [{"id": 1}]
    assert (await deps_plan.rebuild_plan(9, TODAY))["inserted"] == 2
    assert await deps_plan.mark_paid(1, 2, Decimal(3)) is True
    done = await deps_plan.upsert_obligation({"title": "SIM"}, REFS, event_id=77, excerpt="платит 500")
    assert done == {"ok": True, "id": 9, "created": True}
    assert ("source", (9, 77)) in f7.calls
    assert (await deps_plan.upsert_obligation({"scope_ref": "outside"}, REFS))["ok"] is False
    async with sqlite_db() as s:
        await s.execute(text("INSERT INTO fin_plan_items VALUES (1, 9, 'planned', 'rule', '2026-12-01'),"
                             " (2, 9, 'planned', 'owner', '2026-12-01'), (3, 9, 'planned', 'rule', '2027-01-01')"))
        await s.commit()
    assert await deps_plan.mark_overdue(TODAY) == 1  # правку владельца и будущий платёж не трогаем
    assert await deps_plan.run_rules(REFS) == 1
    assert await deps_plan.explanation_of(5) == {"status": "explained"}
    assert await deps_plan.save_explanation(6, "explained", "SIM", 0.8, rule="plan_match") is True
    assert await deps_plan.save_explanation(6, "explained", "другое", 0.9) is False  # первое объяснение остаётся


async def test_inbox_only_to_finance_items(sqlite_db):
    async with sqlite_db() as s:
        await s.execute(text(
            "INSERT INTO inbox_items (id, source_kind, source_ref, status, reaction, tx_id, steps) VALUES"
            " (1, 'transaction', 'tx:1', 'decided', 'to_finance', 1, '[]'), (2, 'event', 'e:2', 'decided', 'assign', NULL, '[]')"))
        await s.commit()
    assert [i["id"] for i in await deps_io.finance_inbox()] == [1]
    assert await deps_io.inbox_count() == 1
    assert await deps_io.inbox_close(1, "заметка", close=False) is True
    assert await deps_io.inbox_count() == 1
    assert await deps_io.inbox_close(2, "чужое") is False
    assert await deps_io.inbox_close(1, "закрыт") is True
    assert await deps_io.inbox_count() == 0


async def test_vera_post(monkeypatch):
    monkeypatch.setenv("INTERNAL_SECRET", "test-secret")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["secret"] = request.headers["X-Internal-Secret"]
        return httpx.Response(200, json={"candidates": []}) if request.url.path == "/ok" else httpx.Response(500)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert deps_io.vera_configured()
    assert await deps_io.vera_post("/ok", {}) == {"candidates": []}
    assert seen["secret"] == "test-secret"
    assert await deps_io.vera_post("/bad", {}) == Unavailable("V1", "HTTP 500")

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(broken), **kw))
    assert await deps_io.vera_post("/ok", {}) == Unavailable("V1", "ConnectError")
