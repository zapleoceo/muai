"""PostgreSQL: миграция 139, её откат и гонки записи по правилу с отзывом, сужением и отменой владельца.

Данные выдуманные: получатель «Shop One», суммы в единицы гривен.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_financier_backlog_pg import SESSIONS
from test_financier_owner_rules_pg import _migrate
from test_financier_runs_migration_pg import (  # noqa: F401 — фикстура схемы
    _apply,
    _url,
    db,
)
from vera_shared.finance import (
    auto_journal,
    explain_owner_rules,
    explain_pass,
    explain_view,
    explain_write,
)
from vera_shared.finance.explain_rules import Explained
from vera_shared.timeutil import utc_naive_now

REFS = {"mono:k1", "mono:k2"}
TABLES = """
CREATE TABLE fin_accounts (id bigint PRIMARY KEY, provider_ref text);
CREATE TABLE fin_transactions (id bigint PRIMARY KEY, account_id bigint, op_type varchar(32), at timestamptz, day date,
  amount numeric(38, 8), currency varchar(16), counterparty_raw text, description text, updated_at timestamp,
  status text, explained_by text, explanation text, explained_at timestamp);
CREATE TABLE console_studio_items (kind text, id text, body jsonb, PRIMARY KEY (kind, id));
INSERT INTO console_studio_items VALUES ('finance_mono', 'self', '{"accounts": {"k1": {}, "k2": {}}}');
INSERT INTO fin_accounts VALUES (1, 'mono:k1'), (2, 'mono:k2');
"""
RULE = ("INSERT INTO fin_explain_rules (pattern, explanation, direction, currency, exact, account_id, source_ref,"
        " answered_at, op_type) VALUES ('shop one', 'Продукты', 'out', 'UAH', true, $1, $2, $3, $4) RETURNING id")


async def _tx(conn, ident: int, account: int, at: datetime) -> None:
    await conn.execute("INSERT INTO fin_transactions (id, account_id, op_type, at, day, amount, currency, counterparty_raw)"
                       " VALUES ($1, $2, 'statement', $3, $4, -5, 'UAH', 'Shop One')",
                       ident, account, at.replace(tzinfo=UTC), at.date())


@pytest_asyncio.fixture
async def ledger(db, monkeypatch):  # noqa: F811
    conn, schema = db
    await _apply(conn, schema)
    await conn.execute(TABLES)
    for name in ("106_fin_explanations.sql", "128_fin_explain_rule_source.sql", "133_fin_explain_rule_kind.sql"):
        await _migrate(conn, schema, name)
    engine = create_async_engine(_url().replace("postgresql:", "postgresql+asyncpg:", 1),
                                 connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine)
    for module in (auto_journal, *SESSIONS):
        monkeypatch.setattr(module, "get_session", factory)
    try:
        yield conn, schema, factory
    finally:
        await engine.dispose()


async def _refs() -> set[str]:
    return set(REFS)



@pytest.mark.asyncio
async def test_139_keeps_old_rules_in_place_and_rollback_keeps_the_owner_decisions(ledger):
    conn, schema, _ = ledger
    now = utc_naive_now()
    marked = await conn.fetchval(RULE, 1, "tx:1@a", now - timedelta(days=5), "statement")
    legacy = await conn.fetchval(RULE, 2, "tx:2@a", now - timedelta(days=5), None)
    await _tx(conn, 10, 1, now - timedelta(days=1))  # раньше наката: ответ владельца относится и к прошлым таким же
    assert await explain_pass.run_rules(_refs) == 0  # без 139 ничего не пишется
    for _ in range(2):
        await _migrate(conn, schema, "139_fin_auto_journal.sql")
    # прежние правила остались на своём счёте; повторный накат момента не сдвинул
    assert {r["id"] for r in await conn.fetch("SELECT id FROM fin_explain_rules WHERE narrowed")} == {marked, legacy}
    assert await explain_pass.run_rules(_refs) == 1 and (await explain_view.explanation_of(10))["rule"] == f"owner_rule:{marked}"
    fresh = await conn.fetchval(RULE, 1, "tx:3@a", now, "card")
    assert await conn.fetchval("SELECT NOT narrowed FROM fin_explain_rules WHERE id = $1", fresh)

    later = utc_naive_now() + timedelta(minutes=1)
    await _tx(conn, 11, 1, later)
    await _tx(conn, 12, 1, later)
    await _tx(conn, 13, 2, later)  # счёт прежнего правила: оно только предлагается
    assert await explain_pass.run_rules(_refs) == 2
    assert await auto_journal.undo(11)
    await _migrate(conn, schema, "rollback/139_fin_auto_journal.down.sql")
    assert await conn.fetchval("SELECT count(*) FROM fin_explanations") == 0
    assert [tuple(r) for r in await conn.fetch("SELECT tx_id, action FROM fin_auto_journal WHERE tx_id <> 10 ORDER BY id DESC LIMIT 2")] == [
        (12, "rolled_back"), (11, "undone")]
    assert await explain_pass.run_rules(_refs) == 0  # без auto_from ничего не пишется
    plain = await conn.fetchval(RULE, 2, "tx:4@a", now, "card")  # правило прежнего кода

    await _migrate(conn, schema, "139_fin_auto_journal.sql")
    assert await conn.fetchval("SELECT narrowed FROM fin_explain_rules WHERE id = $1", plain)
    assert not await conn.fetchval("SELECT narrowed FROM fin_explain_rules WHERE id = $1", fresh)
    assert await explain_pass.run_rules(_refs) == 2  # операции 10 и 12 записаны снова, отмена 11 не забыта
    assert await explain_view.explanation_of(11) is None


async def _waits(task: asyncio.Task) -> None:
    await asyncio.sleep(0.4)
    assert not task.done()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["revoke", "narrow", "undo"])
async def test_owner_decision_waits_for_the_write_and_withdraws_it(ledger, decision):
    conn, schema, factory = ledger
    await _migrate(conn, schema, "139_fin_auto_journal.sql")
    rule = await conn.fetchval(RULE, 1, "tx:1@a", utc_naive_now(), "statement")
    await _tx(conn, 21, 2, utc_naive_now() + timedelta(minutes=1))
    found = Explained("Продукты", auto_journal.BY_RULE, 1.0, f"owner_rule:{rule}")
    act = {"revoke": lambda: explain_owner_rules.revoke_rule(rule), "narrow": lambda: explain_owner_rules.narrow_rule(rule),
           "undo": lambda: auto_journal.undo(21)}[decision]
    async with factory() as writer:
        assert await explain_write._save(21, found, REFS, "r", session=writer)
        task = asyncio.create_task(act())
        await _waits(task)
        await writer.commit()
    assert await asyncio.wait_for(task, 5)
    assert await conn.fetchval("SELECT count(*) FROM fin_explanations") == 0
    assert [r["action"] for r in await conn.fetch("SELECT action FROM fin_auto_journal ORDER BY id")] == [
        "applied", "undone" if decision == "undo" else "revoked"]
    assert await explain_write._save(21, found, REFS, "r") is False  # запоздавшая запись решения не обходит


@pytest.mark.asyncio
async def test_write_waits_for_an_unfinished_undo(ledger):
    conn, schema, factory = ledger
    await _migrate(conn, schema, "139_fin_auto_journal.sql")
    rule = await conn.fetchval(RULE, 1, "tx:1@a", utc_naive_now(), "statement")
    await _tx(conn, 31, 1, utc_naive_now() + timedelta(minutes=1))
    assert await explain_pass.run_rules(_refs) == 1
    found = Explained("Продукты", auto_journal.BY_RULE, 1.0, f"owner_rule:{rule}")
    async with factory() as owner:
        assert await auto_journal.undo_in(owner, 31)
        task = asyncio.create_task(explain_write._save(31, found, REFS, "r"))
        await _waits(task)
        await owner.commit()
    assert await asyncio.wait_for(task, 5) is False
    assert await explain_view.explanation_of(31) is None


@pytest.mark.asyncio
async def test_two_passes_write_one_row_and_one_journal_entry(ledger):
    conn, schema, _ = ledger
    await _migrate(conn, schema, "139_fin_auto_journal.sql")
    await conn.fetchval(RULE, 1, "tx:1@a", utc_naive_now(), "statement")
    for ident in range(40, 45):
        await _tx(conn, ident, 1, utc_naive_now() + timedelta(minutes=1))
    assert sum(await asyncio.gather(*(explain_pass.run_rules(_refs) for _ in range(3)))) == 5
    assert await conn.fetchval("SELECT count(*) FROM fin_auto_journal") == 5


async def _codeable(conn, schema: str) -> datetime:
    """Накат 139 час назад и пара перевода после него."""
    await _migrate(conn, schema, "139_fin_auto_journal.sql")
    now = utc_naive_now()
    await conn.execute("ALTER TABLE schema_migrations ADD COLUMN applied_at timestamptz NOT NULL DEFAULT now()")
    await conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES ('139_fin_auto_journal', $1)",
                       (now - timedelta(hours=1)).replace(tzinfo=UTC))
    for ident, account in ((41, 1), (42, 2)):
        await _tx(conn, ident, account, now)
    return now


PAIR = ([42, 41], "Перевод", "transfer:41:42", REFS)


@pytest.mark.asyncio
async def test_code_writes_both_halves_only_after_139_and_rollback_removes_them(ledger):
    conn, schema, _ = ledger
    now = await _codeable(conn, schema)
    await _tx(conn, 43, 1, now - timedelta(hours=2))
    assert not await explain_write.write_code([41, 43], "Перевод", "transfer:41:43", REFS)
    assert await conn.fetchval("SELECT count(*) FROM fin_explanations") == 0
    assert await explain_write.write_code(*PAIR)
    assert not await explain_write.write_code(*PAIR)
    rows = await conn.fetch("SELECT tx_id, explained_by, linked_tx_id FROM fin_explanations ORDER BY tx_id")
    assert [tuple(r) for r in rows] == [(41, "code", 42), (42, "code", 41)]
    await _migrate(conn, schema, "rollback/139_fin_auto_journal.down.sql")
    assert await conn.fetchval("SELECT count(*) FROM fin_explanations") == 0
    assert await conn.fetchval("SELECT count(*) FROM fin_auto_journal WHERE action = 'rolled_back'") == 2


@pytest.mark.asyncio
async def test_undo_and_code_writing_at_once_leave_no_half_of_a_pair(ledger):
    conn, schema, _ = ledger
    await _codeable(conn, schema)
    for _ in range(10):
        await asyncio.wait_for(asyncio.gather(
            explain_write.write_code(*PAIR), auto_journal.undo(41), explain_write.write_code(*PAIR), auto_journal.undo(42)), 20)
        assert await conn.fetchval("SELECT count(*) FROM fin_explanations") in (0, 2)
    await explain_write.write_code(*PAIR)
    await auto_journal.undo(42)
    assert not await explain_write.write_code(*PAIR)  # отмена навсегда
    assert await conn.fetchval("SELECT count(*) FROM fin_explanations") == 0
