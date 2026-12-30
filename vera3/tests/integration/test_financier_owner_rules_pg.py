"""PostgreSQL: миграции 128 и 133, правило из ответа владельца, версии, отзыв и одно действующее правило при гонке.

Данные выдуманные: получатели «Shop One», суммы в единицы гривен.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from dashboard.console.financier import (
    backlog_answers,
    backlog_queue,
    backlog_reads,
    deps,
    deps_plan,
    journal,
    owner_queue,
    review_memory,
    suggestion_groups,
    suggestions,
)
from dashboard.console.studio_team import state as st
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_financier_backlog_pg import SESSIONS
from test_financier_runs_migration_pg import (  # noqa: F401 — фикстура схемы
    MIGRATIONS,
    _apply,
    _sql,
    _url,
    db,
)
from vera_shared.finance import explain_answers, explain_owner_rules, feed

NOW = datetime(2026, 12, 22, 12, 0)
REFS = {"mono:mine"}
TABLES = """
CREATE TABLE fin_accounts (id bigint PRIMARY KEY, provider_ref text);
CREATE TABLE fin_transactions (id bigint PRIMARY KEY, account_id bigint, op_type varchar(32), at timestamptz, day date,
  amount numeric(38, 8), currency varchar(16), counterparty_raw text, description text, updated_at timestamp,
  status text, explained_by text, explanation text, explained_at timestamp);
CREATE TABLE events (id bigint PRIMARY KEY, triage_status text, source text, account text, metadata jsonb);
CREATE TABLE event_money (event_id bigint, amount numeric(20, 2), currency varchar(8), occurred_at timestamp, created_at timestamp);
CREATE TABLE fin_tx_links (tx_id bigint, event_id bigint, kind text);
CREATE TABLE fin_plan_items (id bigint PRIMARY KEY, tx_id bigint);
CREATE TABLE fin_auto_journal (tx_id bigint, rule text, action text, at timestamp);
INSERT INTO fin_accounts VALUES (1, 'mono:mine'), (2, 'mono:other');
INSERT INTO fin_transactions (id, account_id, op_type, at, day, amount, currency, counterparty_raw, updated_at) VALUES
  (1, 1, 'statement', '2026-01-05 09:00+00', '2026-01-05', -7, 'UAH', 'Shop One', '2026-01-06'),
  (2, 1, 'statement', '2026-01-06 09:00+00', '2026-01-06', -9, 'UAH', ' shop  one', '2026-01-07'),
  (3, 1, 'statement', '2026-01-07 09:00+00', '2026-01-07', -7, 'UAH', 'Shop One Plus', '2026-01-08'),
  (4, 2, 'statement', '2026-01-08 09:00+00', '2026-01-08', -7, 'UAH', 'Shop One', '2026-01-09');
INSERT INTO financier_seen SELECT 'tx:' || n, 'd:x', 0, 'done', '2026-12-20' FROM generate_series(1, 3) n;
"""
ANSWER = ("UPDATE fin_transactions SET status = 'explained', explained_by = 'owner', explanation = $2,"
          " explained_at = $3, updated_at = $3 WHERE id = $1")


async def _migrate(conn, schema: str, name: str) -> None:
    await conn.execute(_sql(MIGRATIONS / name, schema))


@pytest.mark.asyncio
async def test_owner_answer_rule_on_postgres(db, monkeypatch):  # noqa: F811
    conn, schema = db
    await _apply(conn, schema)
    await conn.execute(TABLES)
    await _migrate(conn, schema, "106_fin_explanations.sql")
    for _ in range(2):  # повторный накат ничего не меняет
        await _migrate(conn, schema, "128_fin_explain_rule_source.sql")
    await conn.execute("INSERT INTO fin_explain_rules (pattern, explanation, archived) VALUES ('any kind', 'Прежнее', false)")
    for _ in range(2):
        await _migrate(conn, schema, "133_fin_explain_rule_kind.sql")
    assert await conn.fetchval("SELECT count(*) FROM fin_explain_rules WHERE op_type IS NULL AND NOT archived") == 1
    await conn.execute("DELETE FROM fin_explain_rules")
    engine = create_async_engine(_url().replace("postgresql:", "postgresql+asyncpg:", 1),
                                 connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine)
    for module in (backlog_queue, backlog_reads, deps, *SESSIONS, st, review_memory, suggestion_groups, suggestions):
        monkeypatch.setattr(module, "get_session", factory.begin)
    fresh = (NOW - timedelta(days=2)).replace(tzinfo=UTC)

    async def answer(ident, words, at):
        await conn.execute(ANSWER, ident, words, at)
        async with factory() as s:
            tx = (await s.execute(text("SELECT id, account_id, op_type, amount, currency, counterparty_raw"
                                       " FROM fin_transactions WHERE id = :i"), {"i": ident})).one()
            assert await explain_answers.add_answer(s, tx, words, at)
            await s.commit()

    async def reasons():
        return (await backlog_queue.progress(REFS, "aaaaaaaa", NOW))["reasons"]

    try:
        assert await explain_owner_rules.learning_ready()
        for _ in range(2):  # повтор того же ответа ничего не добавляет
            await answer(1, "Продукты", datetime(2026, 12, 21, 10))
        rule, = await explain_owner_rules.rules()
        assert (rule.pattern, rule.exact, rule.account_id, rule.version, rule.direction, rule.currency, rule.op_type) == (
            "shop one", True, 1, 1, "out", "UAH", "statement")
        assert rule.source_ref == "tx:1@2026-12-21T10:00:00" and rule.answered_at == datetime(2026, 12, 21, 10)
        # старая операция того же получателя возвращается, похожий получатель и чужой счёт — нет
        assert await reasons() == {"changed": 1, "owner_rule": 1}
        assert await backlog_queue.due(REFS, "aaaaaaaa", NOW, fresh=fresh) == [1, 2]
        found =await deps_plan.rule_explanation({"id": 2, "account_id": 1, "at": datetime(2026, 1, 6, tzinfo=UTC),
                                                  "amount": -9, "currency": "UAH", "counterparty_raw": " shop  one", "op_type": "statement"})
        assert (found["rule_id"], found["version"], found["source_ref"]) == (rule.id, 1, rule.source_ref)
        await conn.execute("UPDATE financier_seen SET updated_at = now() AT TIME ZONE 'UTC' + interval '1 minute'")
        assert await reasons() == {}  # каждая операция возвращается один раз

        # противоречащий ответ позже: действует он, прежний — в истории
        await answer(2, "Подарки", datetime(2026, 12, 22, 10))
        live, = await explain_owner_rules.rules()
        assert (live.explanation, live.version) == ("Подарки", 2)
        assert await conn.fetchval("SELECT superseded_by FROM fin_explain_rules WHERE id = $1", rule.id) == live.id
        with pytest.raises(asyncpg.UniqueViolationError):  # второго действующего правила база не примет
            await conn.execute("UPDATE fin_explain_rules SET archived = false WHERE id = $1", rule.id)
        assert await conn.fetchval("SELECT count(*) FROM financier_suggestions WHERE status = 'open'") == 0

        # отзыв: правило не действует, подходившие операции один раз возвращаются, ответ не распространяется
        await conn.execute("UPDATE financier_seen SET updated_at = '2026-12-22 11:00'")
        assert await explain_owner_rules.revoke_rule(live.id) and await explain_owner_rules.rules() == []
        assert {r.id for r in await explain_owner_rules.revoked()} == {live.id}
        assert await reasons() == {"owner_rule": 2}
        found, = (await backlog_answers.answers(REFS)).values()
        assert found.tx_id == 2 and found.rejected_at is not None

        # два одинаковых ответа, отзыв, ещё одна операция: текст не предлагается, новый ответ снова действует
        await conn.execute("INSERT INTO fin_transactions SELECT n, 1, 'statement', '2026-01-09 09:00+00', '2026-01-09', -5,"
                           " 'UAH', 'Shop Two' FROM generate_series(5, 7) n")
        await answer(5, "Книги", datetime(2026, 12, 22, 10))
        await answer(6, "Книги", datetime(2026, 12, 22, 11))
        rule, = await explain_owner_rules.rules()
        assert await explain_owner_rules.revoke_rule(rule.id)
        await conn.execute("UPDATE fin_explain_rules SET revoked_at = '2026-12-22 12:00' WHERE id = $1", rule.id)

        async def books():
            return next(a for a in (await backlog_answers.answers(REFS)).values() if a.explanation == "Книги")

        assert await explain_owner_rules.rules() == []
        assert ((await books()).tx_id, (await books()).rejected_at) == (6, datetime(2026, 12, 22, 12))
        await answer(7, "Книги", datetime(2026, 12, 22, 13))
        assert (await books()).rejected_at is None
        rule, = await explain_owner_rules.rules()
        assert await explain_owner_rules.revoke_rule(rule.id)

        # гонка двух ответов о новом получателе: действующее правило одно
        await conn.execute(ANSWER, 3, "Хобби", datetime(2026, 12, 22, 11))
        args = ("shop one plus", "out", "UAH")
        made = await asyncio.gather(*(explain_answers.add_rule(args[0], text, *args[1:], account_id=1, source_ref=ref,
                                                               answered_at=datetime(2026, 12, 22, 11))
                                      for text, ref in (("Хобби", "tx:3@a"), ("Книги", "tx:3@b"))))
        # проигравший вставку получает None, пришедший чуть позже ложится в историю: исход зависит от времени
        assert any(m is not None for m in made)
        assert await conn.fetchval("SELECT count(*) FROM fin_explain_rules WHERE NOT archived") == 1
    finally:
        await engine.dispose()

    # откат 133: правило с видом операции не становится правилом для любого вида
    await conn.execute("UPDATE fin_explain_rules SET archived = true")
    await conn.execute("INSERT INTO fin_explain_rules (pattern, explanation, op_type) VALUES ('kind', 'x', 'card'), ('any', 'x', NULL)")
    await _migrate(conn, schema, "rollback/133_fin_explain_rule_kind.down.sql")
    assert await conn.fetchval("SELECT string_agg(pattern, ',') FROM fin_explain_rules WHERE NOT archived") == "any"
    await conn.execute("UPDATE fin_explain_rules SET source_ref = 'tx:0@a' WHERE pattern = 'any'")

    # откат 128: колонки уходят, правила из ответов архивные, прежний код их не применит
    await _migrate(conn, schema, "rollback/128_fin_explain_rule_source.down.sql")
    assert await conn.fetchval("SELECT count(*) FROM fin_explain_rules WHERE NOT archived") == 0
    assert not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM information_schema.columns"
                                   " WHERE table_schema = $1 AND column_name = 'source_ref')", schema)


@pytest.mark.asyncio
async def test_owner_queue_on_postgres(db, monkeypatch):  # noqa: F811
    """Очередь владельца на настоящей базе: одинаковые операции в одном вопросе, ответ закрывает их, отказ помнится."""
    conn, schema = db
    await _apply(conn, schema)
    await conn.execute(TABLES)
    for migration in ("106_fin_explanations.sql", "128_fin_explain_rule_source.sql", "133_fin_explain_rule_kind.sql"):
        await _migrate(conn, schema, migration)
    await conn.execute("ALTER TABLE fin_accounts ADD COLUMN source text DEFAULT 'mono', ADD COLUMN name text DEFAULT 'Моя'")
    await conn.execute("ALTER TABLE fin_transactions ADD COLUMN category text, ADD COLUMN confidence real")
    engine = create_async_engine(_url().replace("postgresql:", "postgresql+asyncpg:", 1),
                                 connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine)
    for module in (backlog_reads, deps, *SESSIONS, feed, st, suggestion_groups, suggestions):
        monkeypatch.setattr(module, "get_session", factory.begin)

    async def refs():
        return REFS

    monkeypatch.setattr(owner_queue.scope, "confirmed_refs", refs)
    try:
        first = await owner_queue.current()
        assert first["left"] == 1 and [tx["id"] for tx in first["question"]["operations"]] == [3]  # свежая первой
        assert await suggestion_groups.group_open({"tx_ids": [1, 2]}) is True  # разобраны, ответа нет: группа ждёт владельца
        assert await feed.classify(REFS, 1, "Продукты") is True  # ответ об одной из двух одинаковых запомнен правилом
        assert (await owner_queue.current())["left"] == 0 and await suggestion_groups.group_open({"tx_ids": [1]}) is False
        with pytest.raises(owner_queue.NotOwn):
            await owner_queue.skip([3, 4])  # операция 4 на чужом счёте
        for _ in range(2):  # повторный отказ ничего не добавляет
            await owner_queue.skip([3])
        assert await journal.refused_in([1, 2, 3]) == {3} == await journal.refused()
        assert await owner_queue.current() == {"available": True, "question": None, "left": 0}
        assert await conn.fetchval("SELECT count(*) FROM financier_suggestions WHERE kind = 'question'") == 1
        rule, = await explain_owner_rules.rules()
        assert await explain_owner_rules.revoke_rule(rule.id)  # отзыв правила: вторая операция снова в очереди
        assert [tx["id"] for tx in (await owner_queue.current())["question"]["operations"]] == [2]
    finally:
        await engine.dispose()
