"""PostgreSQL: миграция 101 и её откат, репозиторий обязательств, правила плана, перенос из календаря (F7)."""
from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from pathlib import Path

import asyncpg
import pytest
from dashboard.console.finance import obligations_import as runner
from dashboard.console.studio_team import state as st
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.finance import obligations, plan_repo
from vera_shared.finance import obligations_import as importer
from vera_shared.finance.obligations import MANUAL_SELF, ObligationDraft

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"
TODAY = date(2026, 12, 19)
REFS = {"mono:k1"}
OWNER_MIGRATION = "111_fin_obligation_owner_fields.sql"
F7_TABLES = ("fin_parties", "fin_obligations", "fin_obligation_sources", "fin_plan_items")
CATALOG = """
SELECT string_agg(x, '|' ORDER BY x) FROM (
    SELECT 'c:' || table_name || '.' || column_name || ':' || data_type || ':' || is_nullable
      FROM information_schema.columns WHERE table_schema = 'public'
    UNION ALL SELECT 'i:' || indexname || ':' || indexdef FROM pg_indexes WHERE schemaname = 'public'
    UNION ALL SELECT 's:' || sequence_name FROM information_schema.sequences WHERE sequence_schema = 'public'
    UNION ALL SELECT 'k:' || conname FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace
      WHERE n.nspname = 'public'
) t(x)"""
SECRET = "enc:do-not-log"
# Действующее обязательство без единой строки правила — план не достроен.
ORPHANS = ("SELECT count(*) FROM fin_obligations o WHERE o.status = 'active' AND NOT EXISTS"
           " (SELECT 1 FROM fin_plan_items p WHERE p.obligation_id = o.id AND p.generated_by IN ('rule', 'owner'))")


def _sql(name: str) -> str:
    text = (MIGRATIONS / name).read_text(encoding="utf8")
    return "\n".join(line for line in text.splitlines() if not line.startswith("\\"))


def _test_url() -> str:
    import os

    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    return url


def _rec(ident: str, kind: str = "payable", **kw) -> dict:
    return {"rev": 1, "kind": kind, "day": "2026-12-10", "amount": "123.45", "currency": "USD",
            "title": "Секретный долг " + ident, "category": "", "account": "", "payer": "self",
            "account_owner": "self", "repeat": "once", "payments": {}, "archived": False, **kw}


async def _seed() -> None:
    mono = {"account": "mono · Мои · 1234", "currency": "UAH", "active": True}
    await st.put("finance_mono", "self", {"encrypted": SECRET, "accounts": {"k1": mono}})
    await st.put("finance_mono", "mother", {"encrypted": SECRET,
                                            "accounts": {"k2": {**mono, "account": "mono · Мамины · 9"}}})
    await st.put("finance", "p1", _rec("p1"))
    await st.put("finance", "r1", _rec("r1", "receivable", currency="UAH", account="mono · Мои · 1234",
                                       settled="2026-12-11"))
    await st.put("finance", "b1", _rec("b1", "bill", repeat="monthly", day="2026-11-05",
                                       payments={"2026-11": "2026-11-05"}))
    await st.put("finance", "m1", _rec("m1", account="mono · Мамины · 9"))
    await st.put("finance", "o1", _rec("o1", payer="other"))
    await st.put("finance", "x1", _rec("x1", archived=True))
    await st.put("finance_calendar_snapshot", "latest", {"month": "2026-12", "as_of_day": "2026-12-19", "incomes": [
        {"key": "projection-9", "title": "Зарплата", "currency": "USD", "category": "salary",
         "end": "2026-12-28", "min": "917.31", "status": "forecast"}]})


async def _fresh(pg_schema_reset) -> tuple[asyncpg.Connection, str]:
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    # Сбой подготовки не должен оставить соединение в прерванной транзакции с блокировками:
    # следующий тест тогда ждал бы DROP бесконечно и съедал таймаут job.
    await conn.execute("SET lock_timeout = '10s'")
    try:
        await conn.execute("DROP SCHEMA IF EXISTS rollback_101 CASCADE")
        await conn.execute("DROP TABLE IF EXISTS fin_plan_items, fin_obligation_sources, fin_obligations,"
                           " fin_parties")
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP VIEW IF EXISTS fin_postings")
        await conn.execute("DROP TABLE IF EXISTS fin_tx_links, fin_transactions, fin_balances, fin_records,"
                           " fin_sync_state, fin_accounts")
        await _seed()
        await conn.execute(_sql("094_finance_tables.sql"))
        await conn.execute(_sql("095_finance_mirror.sql"))
        before = await conn.fetchval(CATALOG)
        for _ in range(2):
            await conn.execute(_sql("101_fin_obligations.sql"))
            await conn.execute(_sql(OWNER_MIGRATION))
    except BaseException:
        await conn.close()
        await close_engine()
        raise
    return conn, before


async def _kv(conn: asyncpg.Connection) -> list:
    return [tuple(r) for r in await conn.fetch("SELECT kind, id, body::text FROM console_studio_items ORDER BY 1, 2")]


async def _refs() -> set[str]:
    return set(REFS)


async def _rows(conn: asyncpg.Connection, schema: str = "public") -> dict:
    return {t: [tuple(r) for r in await conn.fetch(f"SELECT * FROM {schema}.{t} ORDER BY 1, 2")] for t in F7_TABLES}


@pytest.mark.asyncio
async def test_migration_101_idempotent_and_rollback_exact_when_empty(pg_schema_reset):
    conn, before = await _fresh(pg_schema_reset)
    try:
        after = await conn.fetchval(CATALOG)
        assert after != before and all(f"c:{t}.id" in after or t == "fin_obligation_sources" for t in F7_TABLES)
        await conn.execute(_sql("rollback/101_fin_obligations.down.sql"))
        assert await conn.fetchval(CATALOG) == before
        assert await conn.fetchval("SELECT to_regnamespace('rollback_101')") is None
        await conn.execute(_sql("101_fin_obligations.sql"))
        await conn.execute(_sql(OWNER_MIGRATION))
        assert await conn.fetchval(CATALOG) == after
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_off_by_default_dry_run_writes_nothing(pg_schema_reset, monkeypatch):
    monkeypatch.delenv(importer.FLAG, raising=False)
    conn, _ = await _fresh(pg_schema_reset)
    try:
        kv = await _kv(conn)
        report = await runner.run(apply=True, today=TODAY, refs=_refs)
        assert (report["mode"], report["written"], report["candidates"]) == ("dry-run", 0, 4)
        assert report["skipped"] == {"archived": 1, "scope": 2}
        assert all(row["match"] for row in report["parity"])
        assert await conn.fetchval("SELECT count(*) FROM fin_obligations") == 0
        monkeypatch.setenv(importer.FLAG, "apply")
        assert (await runner.run(apply=False, today=TODAY, refs=_refs))["written"] == 0
        assert await conn.fetchval("SELECT count(*) FROM fin_plan_items") == 0
        assert await _kv(conn) == kv
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_import_scope_idempotency_parity_and_logs(pg_schema_reset, monkeypatch, caplog):
    monkeypatch.setenv(importer.FLAG, "apply")
    conn, _ = await _fresh(pg_schema_reset)
    try:
        kv = await _kv(conn)
        with caplog.at_level(logging.INFO):
            first = await runner.run(apply=True, today=TODAY, refs=_refs)
        assert first["written"] == 4 and all(row["match"] for row in first["parity_tables"])
        scopes = dict(await conn.fetch("SELECT origin_ref, scope_ref FROM fin_obligations"))
        assert scopes == {"ledger:p1": MANUAL_SELF, "ledger:r1": "mono:k1", "ledger:b1": MANUAL_SELF,
                          "calendar:2026-12:projection-9": MANUAL_SELF}
        counts = await conn.fetchval("SELECT (SELECT count(*) FROM fin_obligations) || '/' ||"
                                     " (SELECT count(*) FROM fin_plan_items)")
        second = await runner.run(apply=True, today=TODAY, refs=_refs)
        assert second["written"] == 0 and all(row["match"] for row in second["parity_tables"])
        assert await conn.fetchval("SELECT (SELECT count(*) FROM fin_obligations) || '/' ||"
                                   " (SELECT count(*) FROM fin_plan_items)") == counts
        bill = await conn.fetch("SELECT p.slot, p.status, p.generated_by FROM fin_plan_items p JOIN fin_obligations o"
                                " ON o.id = p.obligation_id WHERE o.origin_ref = 'ledger:b1' ORDER BY slot")
        assert [tuple(r) for r in bill][:2] == [("2026-11", "paid", "migration"), ("2026-12", "overdue", "rule")]
        assert await _kv(conn) == kv
        text = caplog.text + repr(first) + repr(second)
        for leak in ("123.45", "917.31", "Секретный", "Зарплата", SECRET):
            assert leak not in text
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_scope_rechecked_at_write_and_undo_import_exact(pg_schema_reset, monkeypatch):
    monkeypatch.setenv(importer.FLAG, "apply")
    conn, _ = await _fresh(pg_schema_reset)
    try:
        own = await obligations.upsert_obligation(ObligationDraft(
            direction="i_owe", kind="other", title="своё", currency="USD", scope_ref=MANUAL_SELF, source="owner"), REFS)
        before = await _rows(conn)
        calls = iter([{"mono:k1"}, set()])

        async def revoked() -> set[str]:
            return next(calls)

        report = await runner.run(apply=True, today=TODAY, refs=revoked)
        assert (report["written"], report["out_of_scope_at_write"]) == (3, 1)
        assert await conn.fetchval("SELECT count(*) FROM fin_obligations WHERE scope_ref = 'mono:k1'") == 0
        assert await obligations.undo_import(report["batch"]) == {"deleted": 3, "kept": []}
        assert await _rows(conn) == before and own is not None
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_interrupted_import_is_repaired_on_retry_without_touching_owner_edits(pg_schema_reset, monkeypatch):
    monkeypatch.setenv(importer.FLAG, "apply")
    conn, _ = await _fresh(pg_schema_reset)
    real = plan_repo.rebuild_plan

    async def broken(obligation_id: int, today: date) -> dict[str, int]:
        origin = await conn.fetchval("SELECT origin_ref FROM fin_obligations WHERE id = $1", obligation_id)
        if origin == "ledger:b1":
            raise ConnectionError("обрыв между обязательством и планом")
        return await real(obligation_id, today)

    try:
        monkeypatch.setattr(plan_repo, "rebuild_plan", broken)
        with pytest.raises(ConnectionError):
            await runner.run(apply=True, today=TODAY, refs=_refs)
        orphans = await conn.fetchval(ORPHANS)
        assert orphans == 1
        edited = await conn.fetchval("SELECT p.id FROM fin_plan_items p JOIN fin_obligations o"
                                     " ON o.id = p.obligation_id WHERE o.origin_ref = 'ledger:p1'")
        assert await obligations.edit_plan_item(edited, {"amount": Decimal(1)}, REFS)
        monkeypatch.setattr(plan_repo, "rebuild_plan", real)
        retry = await runner.run(apply=True, today=TODAY, refs=_refs)
        assert retry["repaired"] == 1 and retry["written"] == 4 - (await conn.fetchval(
            "SELECT count(*) FROM fin_obligations WHERE import_batch <> $1", retry["batch"]))
        assert await conn.fetchval(ORPHANS) == 0
        assert await conn.fetchval("SELECT count(*) FROM fin_obligations") == 4
        assert tuple(await conn.fetchrow("SELECT amount, generated_by FROM fin_plan_items WHERE id = $1",
                                         edited)) == (Decimal(1), "owner")
        again = await runner.run(apply=True, today=TODAY, refs=_refs)
        assert (again["written"], again["repaired"]) == (0, 0)
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_undo_import_keeps_obligations_touched_after_import(pg_schema_reset, monkeypatch):
    monkeypatch.setenv(importer.FLAG, "apply")
    conn, _ = await _fresh(pg_schema_reset)
    try:
        report = await runner.run(apply=True, today=TODAY, refs=_refs)
        ids = dict(await conn.fetch("SELECT origin_ref, id FROM fin_obligations"))
        item = {ref: await conn.fetchval("SELECT id FROM fin_plan_items WHERE obligation_id = $1 AND"
                                         " generated_by = 'rule' ORDER BY slot LIMIT 1", ids[ref])
                for ref in ("ledger:p1", "ledger:b1")}
        assert await obligations.edit_plan_item(item["ledger:p1"], {"amount": Decimal(5)}, REFS)
        assert await obligations.mark_paid(item["ledger:b1"], 900, Decimal(1))
        assert await obligations.add_source(ids["ledger:r1"], 41, "договорённость")
        kept = sorted([ids["ledger:p1"], ids["ledger:b1"], ids["ledger:r1"]])
        before = await _rows(conn)
        assert await obligations.undo_import(report["batch"]) == {"deleted": 1, "kept": kept}
        after = await _rows(conn)
        assert [r[0] for r in after["fin_obligations"]] == kept
        survivors = [r for r in before["fin_plan_items"] if r[1] in kept]
        assert after["fin_plan_items"] == survivors
        assert after["fin_obligation_sources"] == before["fin_obligation_sources"]
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_rollback_101_with_data_is_lossless(pg_schema_reset, monkeypatch):
    monkeypatch.setenv(importer.FLAG, "apply")
    conn, before = await _fresh(pg_schema_reset)
    try:
        await runner.run(apply=True, today=TODAY, refs=_refs)
        data = await _rows(conn)
        await conn.execute(_sql("rollback/101_fin_obligations.down.sql"))
        assert await conn.fetchval(CATALOG) == before
        assert await _rows(conn, "rollback_101") == data
        # Второй откат поверх неразобранного первого — стоп, ничего не перезаписывается.
        await conn.execute("CREATE TABLE fin_parties (id int); INSERT INTO fin_parties VALUES (1)")
        with pytest.raises(asyncpg.RaiseError):
            await conn.execute(_sql("rollback/101_fin_obligations.down.sql"))
        await conn.execute("ROLLBACK")
        await conn.execute("DROP TABLE fin_parties")
        for table in F7_TABLES:
            await conn.execute(f"ALTER TABLE rollback_101.{table} SET SCHEMA public")
        await conn.execute(_sql("101_fin_obligations.sql"))
        assert await _rows(conn) == data
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_rebuild_keeps_owner_edit_mark_paid_idempotent_and_feed(pg_schema_reset):
    conn, _ = await _fresh(pg_schema_reset)
    try:
        assert await obligations.upsert_obligation(ObligationDraft(
            direction="i_owe", kind="debt", title="мамин", currency="USD", scope_ref="mono:k2", source="owner"),
            REFS) is None
        ident, created = await obligations.upsert_obligation(ObligationDraft(
            direction="i_owe", kind="debt", title="долг", currency="USD", scope_ref=MANUAL_SELF, source="owner",
            total_amount=Decimal(100), remaining_amount=Decimal(100),
            schedule={"period": "monthly", "day": 20, "start": "2026-12", "amount": "40"}), REFS)
        assert created
        assert await plan_repo.rebuild_plan(ident, TODAY) == {"inserted": 3, "updated": 0, "cancelled": 0}
        assert await plan_repo.rebuild_plan(ident, TODAY) == {"inserted": 0, "updated": 0, "cancelled": 0}
        items = {r["slot"]: r["id"] for r in await conn.fetch("SELECT id, slot FROM fin_plan_items")}
        assert await obligations.edit_plan_item(items["2027-01"], {"amount": Decimal(55)}, REFS)
        with pytest.raises(ValueError):
            await obligations.edit_plan_item(items["2027-01"], {"generated_by": "rule"}, REFS)
        await conn.execute("UPDATE fin_obligations SET schedule = jsonb_set(schedule, '{amount}', '\"30\"')")
        await plan_repo.rebuild_plan(ident, date(2026, 12, 21))
        plan = {r["slot"]: (r["amount"], r["status"], r["generated_by"])
                for r in await conn.fetch("SELECT slot, amount, status, generated_by FROM fin_plan_items")}
        assert plan["2027-01"] == (Decimal(55), "planned", "owner")
        assert plan["2026-12"] == (Decimal(30), "overdue", "rule")
        assert await obligations.mark_paid(items["2026-12"], 501, Decimal(30))
        assert await obligations.mark_paid(items["2026-12"], 501, Decimal(30))
        assert not await obligations.mark_paid(items["2026-12"], 502, Decimal(30))
        assert await conn.fetchval("SELECT remaining_amount FROM fin_obligations WHERE id = $1", ident) == 70
        assert await obligations.paid_txs(REFS) == {501: (ident, True)}
        assert await obligations.live_titles(REFS) == [{"id": ident, "title": "долг", "kind": "debt", "direction": "i_owe", "currency": "USD"}]
        assert await obligations.add_source(ident, 77, "договорились")
        assert not await obligations.add_source(ident, 77, "договорились")
        floating = (await obligations.upsert_obligation(ObligationDraft(
            direction="owed_to_me", kind="project", title="SIM", currency="USD", scope_ref="mono:k1",
            source="agent", schedule={"period": "once", "due_latest": "2027-01-02", "amount": "10",
                                      "estimate": True}), REFS))[0]
        await plan_repo.rebuild_plan(floating, TODAY)
        feed = await obligations.plan_feed(REFS, TODAY, date(2027, 3, 31))
        assert [(r["title"], r["floating"]) for r in feed] == [
            ("SIM", True), ("долг", False), ("долг", False)]
        assert feed[0]["due_text"] == "крайний срок 02.01.2027"
        assert await obligations.plan_feed(set(), TODAY, date(2027, 3, 31)) == feed[1:]
        assert [o["title"] for o in await obligations.list_obligations(REFS, "owed_to_me")] == ["SIM"]
        await conn.execute("UPDATE fin_obligations SET status = 'closed' WHERE id = $1", ident)
        assert (await plan_repo.rebuild_plan(ident, TODAY))["cancelled"] == 1
        with pytest.raises(LookupError):
            await plan_repo.rebuild_plan(10**9, TODAY)
    finally:
        await conn.close()
        await close_engine()
