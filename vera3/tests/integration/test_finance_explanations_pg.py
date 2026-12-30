"""PostgreSQL: миграция 106 (таблицы объяснений) идемпотентна, откат убирает только их и не трогает fin_*."""
from __future__ import annotations

import asyncio
import os
from contextlib import suppress
from pathlib import Path

import asyncpg
import pytest
from dashboard.console.finance import explain_worker
from sqlalchemy.engine import make_url
from vera_shared.db import (
    models_console,  # noqa: F401 - register KV storage in the isolated PG fixture.
)
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.finance import (
    explain_answers,
    explain_view,
    explain_write,
    feed,
)
from vera_shared.finance.explain_rules import Explained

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
        found = Explained("x", "rule", 0.9, "r")
        assert await explain_write._save(tx, found, {"mono:k1"}, "run-1") is True
        await conn.execute("DELETE FROM fin_explanations")
        await conn.execute("DELETE FROM console_studio_items WHERE kind = 'finance_mono'")  # отозвали после чтения refs
        assert await explain_write._save(tx, found, {"mono:k1"}, "run-1") is False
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
async def test_worker_respects_migration_and_explains_only_confirmed_postings(monkeypatch, pg_schema_reset):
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
        await conn.execute("DELETE FROM console_studio_items WHERE kind = 'finance_mono'")
        await conn.execute("INSERT INTO console_studio_items (kind, id, body) VALUES ('finance_mono', 'self',"
                           " '{\"accounts\": {\"fixture-own\": {}}}')")
        tx = []
        for key in ("fixture-own", "fixture-other"):
            account = await conn.fetchval(
                "INSERT INTO fin_accounts (source, external_hash, name, provider_ref)"
                " VALUES ('mono',$1,$1,$2) RETURNING id", key, "mono:" + key)
            tx.append(await conn.fetchval(
                "INSERT INTO fin_transactions (account_id, external_hash, op_type, at, day, amount, currency, description)"
                " VALUES ($1,$2,'statement',now(),current_date,-5,'USD','fixture bakery') RETURNING id", account, key))
        monkeypatch.setenv("FINANCE_EXPLAIN", "on")
        assert await explain_worker.tick() == 0
        await conn.execute(_sql(MIGRATIONS / "106_fin_explanations.sql"))
        await explain_answers.add_rule("fixture bakery", "Покупка", direction="out", currency="USD")
        monkeypatch.setenv("FINANCE_EXPLAIN", "off")
        assert await explain_worker.tick() == 0
        assert await conn.fetchval("SELECT count(*) FROM fin_explanations") == 0
        monkeypatch.setenv("FINANCE_EXPLAIN", "on")
        assert await explain_worker.tick() == 1
        assert await explain_worker.tick() == 0
        assert (await explain_view.explanation_of(tx[0]))["explanation"] == "Покупка"
        assert await explain_view.explanation_of(tx[1]) is None
        assert await conn.fetchval("SELECT count(*) FROM fin_transactions WHERE status IS NOT NULL") == 0
    finally:
        await _close_test_connections(conn)


@pytest.mark.asyncio
async def test_revoke_waits_for_our_commit_then_nothing_is_written(pg_schema_reset):
    """Две сессии: A пишет и держит транзакцию, отзыв B ждёт её коммита; после него новый проход не пишет."""
    from vera_shared.db.engine import get_session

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
        found = Explained("x", "rule", 0.9, "r")
        async with get_session() as a:
            assert await explain_write._save(tx[0], found, {"mono:k1"}, "run-1", session=a) is True  # A держит транзакцию
            revoke = asyncio.create_task(conn.execute(
                "DELETE FROM console_studio_items WHERE kind = 'finance_mono' AND id = 'self'"))
            await asyncio.sleep(1.0)
            assert not revoke.done()  # отзыв B ждёт коммита A
            await a.commit()
        await asyncio.wait_for(revoke, 10)  # после коммита A отзыв проходит
        assert await explain_write._save(tx[1], found, {"mono:k1"}, "run-2") is False  # новый проход ничего не пишет
        assert await conn.fetchval("SELECT count(*) FROM fin_explanations") == 1
    finally:
        if revoke is not None and not revoke.done():
            revoke.cancel()
            with suppress(asyncio.CancelledError):
                await revoke
        await _close_test_connections(conn)


@pytest.mark.asyncio
async def test_feed_uses_the_same_explanation_for_review_page_and_owner_edit(monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    monkeypatch.setenv("FINANCE_EXPLAIN", "on")
    await close_engine()
    await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    refs = {"mono:self"}

    async def items(status="", **kwargs):
        return {r["id"]: r for r in (await feed.page(refs, status=status, **kwargs))["items"]}

    try:
        await conn.execute("DROP VIEW IF EXISTS fin_postings")
        await conn.execute("DROP TABLE IF EXISTS fin_explanations, fin_explain_rules, fin_tx_links, fin_transactions,"
                           " fin_balances, fin_records, fin_sync_state, fin_accounts")
        await conn.execute(_sql(MIGRATIONS / "094_finance_tables.sql"))
        own, hidden = [await conn.fetchval(
            "INSERT INTO fin_accounts (source, external_hash, name, provider_ref)"
            " VALUES ('mono',$1,$1,$2) RETURNING id", key, f"mono:{key}") for key in ("self", "hidden")]
        old, auto, review, pending, denied = [await conn.fetchval(
            "INSERT INTO fin_transactions (account_id, external_hash, op_type, at, day, amount, status)"
            " VALUES ($1,$2,'statement',current_date + $3*interval '1 hour',current_date,-5,$4) RETURNING id",
            account, key, hour, state) for account, key, hour, state in (
                (own, "old", 1, "unknown"), (own, "auto", 2, "unknown"), (own, "review", 3, None),
                (own, "pending", 4, None), (hidden, "denied", 5, "unknown"))]

        assert set(await items("unknown")) == {old, auto}
        assert await feed.review_count(refs) == 2
        await feed.classify(refs, old, "Ручная отметка до 106")
        assert (await explain_view.visible_explanations([old, denied], refs))[old]["explained_by"] == "owner"

        await conn.execute(_sql(MIGRATIONS / "106_fin_explanations.sql"))
        await conn.executemany(
            "INSERT INTO fin_explanations (tx_id, status, explanation, explained_by, confidence, linked_tx_id, run_id)"
            " VALUES ($1,$2,$3,'owner',0.8,$4,'test-f5')",
            [(old, "explained", "Автоматическое правило", denied), (auto, "explained", "Правило F5", None),
             (review, "needs_owner", None, None), (denied, "needs_owner", None, None)])

        # Счёт, фильтр и отрисованная строка выбирают один набор полей до LIMIT и курсора.
        assert set(await items("unknown", limit=1)) == {review}
        assert set(await items("explained", limit=1)) == {auto}
        assert set(await items("pending")) == {pending}
        assert await feed.review_count(refs) == 1
        assert (await items())[auto]["explanation"] == "Правило F5"
        assert (await items())[old]["explanation"] == "Ручная отметка до 106"
        visible = await explain_view.visible_explanations([old, auto, review, denied], refs)
        assert set(visible) == {old, auto, review}
        assert visible[old]["linked_tx_id"] is None and visible[old]["explanation"] == "Ручная отметка до 106"
        with pytest.raises(feed.NotFound):
            await feed.classify(refs, denied, "Чужая операция")

        answers = await asyncio.gather(feed.classify(refs, review, "Первый"),
                                       feed.classify(refs, review, "Второй"), return_exceptions=True)
        assert sum(answer is False for answer in answers) == 1  # записан один ответ, правила без отметки нет
        assert sum(isinstance(answer, feed.AlreadyDecided) for answer in answers) == 1
        assert await feed.review_count(refs) == 0
        assert await items("unknown") == {}
        saved = (await items())[review]["explanation"]
        assert saved in ("Первый", "Второй")
        assert (await explain_view.visible_explanations([review], refs))[review]["explanation"] == saved

        await conn.execute("UPDATE fin_transactions SET explained_at = TIMESTAMP '2020-01-01' WHERE id = $1", old)
        await explain_answers.owner_edit(old, "Позднее ручное исправление")
        assert (await items())[old]["explanation"] == "Позднее ручное исправление"
        assert (await explain_view.explanation_of(old))["linked_tx_id"] is None
        assert await explain_write.rollback("test-f5") == 3
        assert (await items())[review]["explanation"] == saved
        assert (await items())[old]["explanation"] == "Позднее ручное исправление"

        monkeypatch.setenv("FINANCE_EXPLAIN", "off")  # записанное объяснение видно при любом значении
        assert (await items())[old]["explanation"] == "Позднее ручное исправление"
        monkeypatch.setenv("FINANCE_EXPLAIN", "on")
        await conn.execute(_sql(ROLLBACK))
        assert set(await items("unknown")) == {auto}
        assert await feed.review_count(refs) == 1
        assert (await items())[review]["explanation"] == saved
    finally:
        await _close_test_connections(conn)
