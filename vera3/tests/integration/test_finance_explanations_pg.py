"""PostgreSQL: миграция 106 (таблицы объяснений) идемпотентна, откат убирает только их и не трогает fin_*."""
from __future__ import annotations

import os
from contextlib import suppress
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy.engine import make_url
from vera_shared.db import models_console  # noqa: F401 - register KV storage in the isolated PG fixture.
from vera_shared.db.engine import close_engine, init_engine

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"
ROLLBACK = MIGRATIONS / "rollback/106_fin_explanations.down.sql"


def _sql(path: Path) -> str:
    return "\n".join(line for line in path.read_text(encoding="utf8").splitlines() if not line.startswith("\\"))


async def _close_test_connections(conn: asyncpg.Connection) -> None:
    try:
        # Sibling tests share this database and reset fin_transactions.
        await conn.execute(_sql(ROLLBACK))
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_migration_twice_check_constraints_and_exact_rollback(pg_schema_reset):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP VIEW IF EXISTS fin_postings")
        await conn.execute("DROP TABLE IF EXISTS fin_explanations, fin_explain_rules, fin_tx_links, fin_transactions,"
                           " fin_balances, fin_records, fin_sync_state, fin_accounts")
        await conn.execute(_sql(MIGRATIONS / "094_finance_tables.sql"))
        account = await conn.fetchval("INSERT INTO fin_accounts (source, external_hash, name) VALUES ('mono','a','A') RETURNING id")
        tx = await conn.fetchval("INSERT INTO fin_transactions (account_id, external_hash, op_type, at, day, amount)"
                                 " VALUES ($1,'h','statement', now(), current_date, -5) RETURNING id", account)
        for _ in range(2):
            await conn.execute(_sql(MIGRATIONS / "106_fin_explanations.sql"))
        await conn.execute("INSERT INTO fin_explanations (tx_id, status, explained_by) VALUES ($1,'explained','rule')", tx)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("INSERT INTO fin_explanations (tx_id, status, explained_by) VALUES ($1,'bogus','rule')", tx + 1)
        # живой контур в самой вставке (PostgreSQL-ветка _live): счёт mono:k1 в документе self — пишем; сняли — нет
        await conn.execute("UPDATE fin_accounts SET provider_ref = 'mono:k1' WHERE id = $1", account)
        await conn.execute("DELETE FROM fin_explanations")
        await conn.execute("DELETE FROM console_studio_items WHERE kind = 'finance_mono'")
        await conn.execute("INSERT INTO console_studio_items (kind, id, body) VALUES ('finance_mono', 'self', '{\"accounts\": {\"k1\": {}}}')")
        from vera_shared.finance import explain_repo
        found = explain_repo.Explained("x", "rule", 0.9, "r")
        assert await explain_repo._save(tx, found, {"mono:k1"}, "run-1") is True
        await conn.execute("DELETE FROM fin_explanations")
        await conn.execute("DELETE FROM console_studio_items WHERE kind = 'finance_mono'")  # отозвали после чтения refs
        assert await explain_repo._save(tx, found, {"mono:k1"}, "run-1") is False
        await conn.execute("INSERT INTO fin_explanations (tx_id, status, explained_by) VALUES ($1,'explained','rule')", tx)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("INSERT INTO fin_explain_rules (pattern, explanation) VALUES ('  ', 'x')")
        await conn.execute("DELETE FROM fin_transactions WHERE id = $1", tx)  # каскад: объяснение уходит с операцией
        assert await conn.fetchval("SELECT count(*) FROM fin_explanations") == 0
        await conn.execute(_sql(ROLLBACK))
        assert await conn.fetchval("SELECT to_regclass('fin_explanations')") is None
        assert await conn.fetchval("SELECT to_regclass('fin_transactions')") is not None
    finally:
        await _close_test_connections(conn)


@pytest.mark.asyncio
async def test_revoke_waits_for_our_commit_then_nothing_is_written(pg_schema_reset):
    """Две сессии: A пишет и держит транзакцию, отзыв B ждёт её коммита; после него новый проход не пишет."""
    import asyncio

    from vera_shared.db.engine import get_session
    from vera_shared.finance import explain_repo

    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    revoke = None
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await conn.execute("DROP VIEW IF EXISTS fin_postings")
        await conn.execute("DROP TABLE IF EXISTS fin_explanations, fin_explain_rules, fin_tx_links, fin_transactions,"
                           " fin_balances, fin_records, fin_sync_state, fin_accounts")
        await conn.execute(_sql(MIGRATIONS / "094_finance_tables.sql"))
        await conn.execute(_sql(MIGRATIONS / "106_fin_explanations.sql"))
        account = await conn.fetchval("INSERT INTO fin_accounts (source, external_hash, name, provider_ref)"
                                      " VALUES ('mono','a','A','mono:k1') RETURNING id")
        tx = [await conn.fetchval("INSERT INTO fin_transactions (account_id, external_hash, op_type, at, day, amount)"
                                  " VALUES ($1,$2,'statement', now(), current_date, -5) RETURNING id", account, f"h{n}")
              for n in (1, 2)]
        await conn.execute("DELETE FROM console_studio_items WHERE kind = 'finance_mono'")
        await conn.execute("INSERT INTO console_studio_items (kind, id, body) VALUES ('finance_mono', 'self',"
                           " '{\"accounts\": {\"k1\": {}}}')")
        found = explain_repo.Explained("x", "rule", 0.9, "r")
        async with get_session() as a:
            assert await explain_repo._save(tx[0], found, {"mono:k1"}, "run-1", session=a) is True  # A держит транзакцию
            revoke = asyncio.create_task(conn.execute(
                "DELETE FROM console_studio_items WHERE kind = 'finance_mono' AND id = 'self'"))
            await asyncio.sleep(1.0)
            assert not revoke.done()  # отзыв B ждёт коммита A
            await a.commit()
        await asyncio.wait_for(revoke, 10)  # после коммита A отзыв проходит
        assert await explain_repo._save(tx[1], found, {"mono:k1"}, "run-2") is False  # новый проход ничего не пишет
        assert await conn.fetchval("SELECT count(*) FROM fin_explanations") == 1
    finally:
        if revoke is not None and not revoke.done():
            revoke.cancel()
            with suppress(asyncio.CancelledError):
                await revoke
        await _close_test_connections(conn)
