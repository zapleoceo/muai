"""Общее для тестов Финансиста (F8): таблицы на SQLite и подставные модули F7/F5 вместо ещё не слитых PR."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from dashboard.console.financier import tables
from sqlalchemy import text
from vera_shared.db import (  # noqa: F401 — как в полном наборе: эти таблицы уже в Base
    models_fx,
    models_money,
)
from vera_shared.db.engine import get_engine

REFS = {"mono:k1"}
NOW = datetime(2026, 12, 19, 10, 0)
TODAY = date(2026, 12, 19)

LEDGER_DDL = (
    "CREATE TABLE fin_accounts (id INTEGER PRIMARY KEY, name TEXT, currency TEXT, provider_ref TEXT)",
    "CREATE TABLE fin_transactions (id INTEGER PRIMARY KEY, account_id INTEGER, op_type TEXT, at TIMESTAMP,"
    " day DATE, amount NUMERIC, currency TEXT, counterparty_raw TEXT, description TEXT)",
    "CREATE TABLE fin_balances (account_id INTEGER, day DATE, amount NUMERIC, estimated BOOLEAN DEFAULT 0,"
    " PRIMARY KEY (account_id, day))",
    "CREATE TABLE fin_tx_links (tx_id INTEGER, event_id INTEGER, kind TEXT, confidence REAL, decided_by TEXT,"
    " PRIMARY KEY (tx_id, event_id))",
    "CREATE TABLE events (id INTEGER PRIMARY KEY, triage_status TEXT, source TEXT, account TEXT, metadata TEXT,"
    " project TEXT DEFAULT 'personal')",
    "CREATE TABLE event_money (id INTEGER PRIMARY KEY, event_id INTEGER, amount NUMERIC, currency TEXT,"
    " occurred_at TIMESTAMP, origin TEXT, excerpt TEXT)",
)
PLAN_DDL = ("CREATE TABLE fin_plan_items (id INTEGER PRIMARY KEY, obligation_id INTEGER, status TEXT, tx_id INTEGER)",)
F5_DDL = ("CREATE TABLE fin_explain_rules (id INTEGER PRIMARY KEY)", "CREATE TABLE fin_explanations (tx_id INTEGER PRIMARY KEY, edited_by_owner BOOLEAN)")


async def ddl(db: Any, statements: tuple[str, ...]) -> None:
    async with db() as s:
        for statement in statements:
            # Другие тесты набора регистрируют свои модели (events, event_money, fx_rates…) в Base — схема теста своя.
            await s.execute(text(f"DROP TABLE IF EXISTS {statement.split()[2]}"))
            await s.execute(text(statement))
        await s.commit()


async def sql(db: Any, statement: str, params: dict[str, Any] | None = None) -> Any:
    async with db() as s:
        result = await s.execute(text(statement), params or {})
        rows = result.all() if result.returns_rows else None
        await s.commit()
    return rows


async def drop(db: Any, *names: str) -> None:
    for name in names:
        await sql(db, f"DROP TABLE IF EXISTS {name}")


async def create_tables() -> None:
    async with get_engine().begin() as conn:
        await conn.run_sync(tables.metadata.create_all)


async def seed_ledger(db: Any) -> None:
    await ddl(db, LEDGER_DDL)
    await sql(db, "INSERT INTO fin_accounts VALUES (1, 'Моя', 'USD', 'mono:k1'), (2, 'Чужая', 'USD', 'mono:k2')")
    for n, account, kind, amount, cp in ((1, 1, "statement", "500", "SIM client"), (2, 1, "card", "-20", "Netflix"),
                                         (3, 2, "statement", "500", "foreign"), (4, 1, "execution", "-1", "x")):
        await sql(db, "INSERT INTO fin_transactions VALUES (:n, :a, :k, :at, :day, :m, 'USD', :cp, NULL)",
                  {"n": n, "a": account, "k": kind, "at": NOW, "day": TODAY, "m": amount, "cp": cp})
    await sql(db, "INSERT INTO fin_balances VALUES (1, '2026-12-18', 100, 0), (1, '2026-12-19', 600, 0)")
    await sql(db, "INSERT INTO events (id, triage_status) VALUES (77, 'done'), (78, 'hidden'), (79, 'done')")
    await sql(db, "INSERT INTO event_money VALUES (1, 77, 500, 'USD', :at, 'media', 'скрин перевода'),"
                  " (2, 78, 500, 'USD', :at, 'text', 'скрытое'), (3, 79, 20, 'USD', :at, 'text', 'Netflix')",
              {"at": NOW})


@dataclass
class FakeF7:
    """Поведение F7 (#311) в объёме, который зовёт Финансист; вызовы записываются."""

    feed: list[dict[str, Any]]
    calls: list[tuple[str, Any]] = field(default_factory=list)

    def module(self) -> SimpleNamespace:
        async def list_obligations(refs: set[str], direction: str) -> list[dict[str, Any]]:
            return [{"id": 9, "direction": direction, "title": "SIM", "terms": "500 в месяц"}] \
                if direction == "owed_to_me" else []

        async def plan_feed(refs: set[str], start: date, end: date) -> list[dict[str, Any]]:
            return list(self.feed)

        async def rebuild_plan(obligation_id: int, today: date) -> dict[str, int]:
            self.calls.append(("rebuild", obligation_id))
            return {"inserted": 2, "updated": 0, "cancelled": 0}

        return SimpleNamespace(list_obligations=list_obligations, plan_feed=plan_feed, rebuild_plan=rebuild_plan)


@dataclass(frozen=True)
class FTx:
    id: int
    account_id: int
    at: datetime
    amount: Decimal
    currency: str | None
    counterparty_raw: str | None
    description: str | None
    op_type: str | None


@dataclass(frozen=True)
class Rule:
    id: int
    pattern: str
    explanation: str


def fake_f5(rules: list[Rule] | None = None, known: dict[int, dict[str, Any]] | None = None) -> dict[str, Any]:
    """explain_rules (#312) и модули запросов F5 (#322), которые зовёт deps_plan: правило владельца по подстроке."""
    def explain(tx: Any, others: Any, owner: list[Rule], **_: Any) -> Any:
        hay = f"{tx.counterparty_raw or ''} {tx.description or ''}".casefold()
        hit = [r for r in owner if r.pattern.casefold() in hay]
        return SimpleNamespace(explanation=hit[0].explanation, explained_by="owner", rule=f"owner_rule:{hit[0].id}") \
            if hit else None

    async def owner_rules() -> list[Rule]:
        return list(rules or [])

    async def explanation_of(tx_id: int) -> dict[str, Any] | None:
        return (known or {}).get(tx_id)

    async def owner_answer(tx_id: int) -> dict[str, Any] | None:
        return None

    async def undone(tx_ids: list[int] | None = None) -> set[tuple[int, str]]:
        return set()

    async def revoked() -> list[Rule]:
        return []

    # При выключенном F5 apply_rules_to (explain_pass) и code_ready (explain_write) не зовутся.
    return {"vera_shared.finance.explain_rules": SimpleNamespace(Tx=FTx, explain=explain),
            "vera_shared.finance.explain_owner_rules": SimpleNamespace(rules=owner_rules, revoked=revoked),
            "vera_shared.finance.explain_view": SimpleNamespace(explanation_of=explanation_of,
                                                                owner_answer=owner_answer, enabled=lambda: False),
            "vera_shared.finance.explain_write": SimpleNamespace(undone=undone)}


def install(monkeypatch: Any, f7: FakeF7 | None = None, f5: dict[str, Any] | None = None) -> None:
    from dashboard.console.financier import deps_plan
    plan = (f7 or FakeF7(feed=[])).module()
    monkeypatch.setattr(deps_plan, "obligations_repo", plan)
    monkeypatch.setattr(deps_plan, "plan_repo", plan)
    for path, fake in (f5 or fake_f5()).items():
        monkeypatch.setattr(deps_plan, path.rpartition(".")[2], fake)


PLAN_ITEM = {"id": 31, "obligation_id": 9, "title": "SIM: оплата за декабрь", "direction": "owed_to_me",
             "due_on": TODAY, "due_latest": None, "amount": Decimal("500"), "amount_is_estimate": False,
             "currency": "USD"}
