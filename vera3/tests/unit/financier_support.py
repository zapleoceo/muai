"""Общее для тестов Финансиста (F8): таблицы на SQLite и подставные модули F7/F5 вместо ещё не слитых PR."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from dashboard.console.financier import runs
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
    "CREATE TABLE event_money (id INTEGER PRIMARY KEY, event_id INTEGER, amount NUMERIC, currency TEXT,"
    " occurred_at TIMESTAMP, origin TEXT, excerpt TEXT)",
)
PLAN_DDL = (
    "CREATE TABLE fin_plan_items (id INTEGER PRIMARY KEY, obligation_id INTEGER, status TEXT, generated_by TEXT,"
    " due_on DATE)",
    "CREATE TABLE fin_explanations (tx_id INTEGER PRIMARY KEY, status TEXT NOT NULL, explanation TEXT,"
    " explained_by TEXT NOT NULL, rule TEXT, confidence REAL, linked_tx_id INTEGER)",
)


async def ddl(db: Any, statements: tuple[str, ...]) -> None:
    async with db() as s:
        for statement in statements:
            # Другие тесты набора регистрируют свои модели (event_money, fx_rates…) в Base — схема теста своя.
            await s.execute(text(f"DROP TABLE IF EXISTS {statement.split()[2]}"))
            await s.execute(text(statement))
        await s.commit()


async def drop(db: Any, *names: str) -> None:
    async with db() as s:
        for name in names:
            await s.execute(text(f"DROP TABLE IF EXISTS {name}"))
        await s.commit()


async def create_runs() -> None:
    async with get_engine().begin() as conn:
        await conn.run_sync(runs.metadata.create_all)


async def seed_ledger(db: Any) -> None:
    await ddl(db, LEDGER_DDL)
    async with db() as s:
        await s.execute(text("INSERT INTO fin_accounts VALUES (1, 'Моя', 'USD', 'mono:k1'), (2, 'Чужая', 'USD', 'mono:k2')"))
        for n, account, kind, amount, cp in ((1, 1, "statement", "500", "SIM client"), (2, 1, "card", "-20", "Netflix"),
                                             (3, 2, "statement", "500", "foreign"), (4, 1, "execution", "-1", "x")):
            await s.execute(text("INSERT INTO fin_transactions VALUES (:n, :a, :k, :at, :day, :m, 'USD', :cp, NULL)"),
                            {"n": n, "a": account, "k": kind, "at": NOW, "day": TODAY, "m": amount, "cp": cp})
        await s.execute(text("INSERT INTO fin_balances VALUES (1, '2026-12-18', 100, 0), (1, '2026-12-19', 600, 0)"))
        await s.execute(text("INSERT INTO event_money VALUES (1, 77, 500, 'USD', :at, 'media', 'скрин перевода')"),
                        {"at": NOW})
        await s.commit()


@dataclass
class FakeF7:
    """Поведение F7 (#311) в объёме, который зовёт Финансист; вызовы записываются."""

    feed: list[dict[str, Any]]
    calls: list[tuple[str, Any]]

    def module(self) -> SimpleNamespace:
        async def list_obligations(refs: set[str], direction: str) -> list[dict[str, Any]]:
            return [{"id": 9, "direction": direction, "title": "SIM", "terms": "500 в месяц"}] \
                if direction == "owed_to_me" else []

        async def plan_feed(refs: set[str], start: date, end: date) -> list[dict[str, Any]]:
            return list(self.feed)

        async def mark_paid(item_id: int, tx_id: int, paid: Decimal) -> bool:
            self.calls.append(("mark_paid", (item_id, tx_id, paid)))
            return True

        async def rebuild_plan(obligation_id: int, today: date) -> dict[str, int]:
            self.calls.append(("rebuild", obligation_id))
            return {"inserted": 2, "updated": 0, "cancelled": 0}

        async def upsert_obligation(draft: Any, refs: set[str]) -> tuple[int, bool] | None:
            self.calls.append(("upsert", draft))
            return None if draft.scope_ref == "outside" else (9, True)

        async def add_source(obligation_id: int, event_id: int, excerpt: str) -> bool:
            self.calls.append(("source", (obligation_id, event_id)))
            return True

        return SimpleNamespace(list_obligations=list_obligations, plan_feed=plan_feed, mark_paid=mark_paid,
                               rebuild_plan=rebuild_plan, upsert_obligation=upsert_obligation, add_source=add_source,
                               ObligationDraft=SimpleNamespace, MANUAL_SELF="manual:self")


def fake_f5(explained: dict[int, dict[str, Any]]) -> SimpleNamespace:
    async def run_rules(refs: set[str]) -> int:
        return 1

    async def explanation_of(tx_id: int) -> dict[str, Any] | None:
        return explained.get(tx_id)

    return SimpleNamespace(run_rules=run_rules, explanation_of=explanation_of)


def install(monkeypatch: Any, f7: FakeF7 | None = None, f5: SimpleNamespace | None = None) -> None:
    from dashboard.console.financier import deps_plan
    fakes = {"vera_shared.finance.obligations": f7 and f7.module(), "vera_shared.finance.plan_repo": f7 and f7.module(),
             "vera_shared.finance.explain_repo": f5}
    monkeypatch.setattr(deps_plan, "module", lambda path: fakes.get(path))


PLAN_ITEM = {"id": 31, "obligation_id": 9, "title": "SIM: оплата за декабрь", "direction": "owed_to_me",
             "due_on": TODAY, "due_latest": None, "amount": Decimal("500"), "amount_is_estimate": False,
             "currency": "USD"}
