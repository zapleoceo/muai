"""PostgreSQL: отбор очереди Финансиста работает на настоящих типах времени и сумм."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from dashboard.console.financier import (
    backlog_answers,
    backlog_queue,
    backlog_reads,
    deps,
    deps_ledger,
    own_transfer,
    review_memory,
    suggestion_groups,
    suggestions,
    transfer_scan,
)
from dashboard.console.studio_team import state as st
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_financier_runs_migration_pg import (  # noqa: F401 — фикстура схемы
    _apply,
    _url,
    db,
)
from vera_shared.finance import (
    explain_answers,
    explain_owner_rules,
    explain_pass,
    explain_view,
    explain_write,
)

# Запросы F5, которые открывают сессию: подмена get_session нужна каждому
SESSIONS = (explain_answers, explain_owner_rules, explain_pass, explain_view, explain_write)
NOW = datetime(2026, 12, 22, 12, 0)
REFS = {"mono:mine"}
TABLES = """
CREATE TABLE fin_accounts (id bigint PRIMARY KEY, provider_ref text);
CREATE TABLE fin_transactions (id bigint PRIMARY KEY, account_id bigint, op_type varchar(32), at timestamptz, day date,
  amount numeric(38, 8), currency varchar(16), counterparty_raw text, description text, updated_at timestamp,
  status text, explained_by text, explanation text, explained_at timestamp);
CREATE TABLE events (id bigint PRIMARY KEY, triage_status text, source text, account text, metadata jsonb);
CREATE TABLE event_money (id bigint PRIMARY KEY, event_id bigint, amount numeric(20, 2), currency varchar(8),
  created_at timestamp, occurred_at timestamp DEFAULT '2026-01-05');
CREATE TABLE fin_tx_links (tx_id bigint, event_id bigint, kind text);
CREATE TABLE fin_explanations (tx_id bigint PRIMARY KEY, explained_at timestamp);
CREATE TABLE fin_explain_rules (id bigint PRIMARY KEY, pattern text, archived boolean DEFAULT false, created_at timestamp,
  explanation text DEFAULT 'Магазин', direction text, currency text);
CREATE TABLE fin_plan_items (id bigint PRIMARY KEY, tx_id bigint);
CREATE TABLE fin_auto_journal (tx_id bigint, rule text, action text, at timestamp);
INSERT INTO fin_accounts VALUES (1, 'mono:mine'), (2, 'mono:other');
INSERT INTO events VALUES (7, 'done', 'telegram', 'me', '{}');
INSERT INTO fin_transactions SELECT n, CASE WHEN n = 9 THEN 2 ELSE 1 END, CASE WHEN n < 3 THEN 'card' ELSE 'statement' END, '2026-01-05 09:00+00',
  '2026-01-05', -n, 'UAH', CASE WHEN n < 3 THEN 'Магазин' END, NULL, '2026-01-06' FROM generate_series(1, 9) n;
"""


@pytest.mark.asyncio
async def test_queue_selection_on_postgres(db, monkeypatch):  # noqa: F811
    conn, schema = db
    await _apply(conn, schema)
    await conn.execute(TABLES)
    engine = create_async_engine(_url().replace("postgresql:", "postgresql+asyncpg:", 1),
                                 connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine)
    for module in (backlog_queue, backlog_reads, deps, deps_ledger, *SESSIONS, st, review_memory, suggestion_groups,
                   suggestions):
        monkeypatch.setattr(module, "get_session", factory.begin)
    fresh = (NOW - timedelta(days=2)).replace(tzinfo=UTC)

    async def due(**options):
        return await backlog_queue.due(REFS, "aaaaaaaa", NOW, fresh=fresh, **options)

    try:
        assert await due(after=6, limit=4) == [7, 8, 1, 2]  # круг от курсора, чужой счёт не входит
        await conn.execute(
            "INSERT INTO financier_seen SELECT 'tx:' || n, CASE n WHEN 1 THEN 'maaaaaaaa:x' WHEN 2 THEN 'mbbbbbbbb:x'"
            " ELSE 'd:x' END, 0, 'done', '2026-12-20' FROM generate_series(1, 7) n;"
            "INSERT INTO financier_seen VALUES ('tx:8', 'x', 3, 'error', '2026-12-22 11:58');"
            "INSERT INTO event_money VALUES (1, 7, 3, 'uah', '2026-12-21');"
            "INSERT INTO fin_tx_links VALUES (4, 7, 'receipt');"
            "INSERT INTO fin_explanations VALUES (5, '2026-12-21');"
            "INSERT INTO fin_explain_rules VALUES (1, 'МАГАЗИН', false, '2026-12-19');"
            "UPDATE fin_transactions SET updated_at = '2026-12-21' WHERE id = 6")
        assert await due() == [2, 3, 4, 5, 6]
        assert await due(limit=2, skip={2, 3}) == [4, 5]
        assert await backlog_queue.progress(REFS, "aaaaaaaa", NOW) == {
            "total": 8, "done": 1, "unknown": 1, "asked": 1, "left": 6,  # проверенная без ответа ждёт владельца
            "reasons": {"changed": 1, "document": 1, "explained": 1, "receipt": 1, "retry_later": 1, "rules": 1}}
        await conn.execute("UPDATE fin_explain_rules SET created_at = '2026-12-21'")
        assert (await backlog_queue.progress(REFS, "aaaaaaaa", NOW))["reasons"]["owner_rule"] == 2
        assert 8 in await backlog_queue.due(REFS, "aaaaaaaa", NOW + timedelta(minutes=5), fresh=fresh)  # пауза после сбоя прошла
        found = await backlog_answers.similar(REFS, {"account_id": 1, "amount": "-1", "currency": "UAH", "op_type": "card",
                                                    "counterparty_raw": "магазин "})
        assert found["count"] == 2 and found["tx_ids"] == [1, 2] and found["amount_max"] == 2
        assert await backlog_answers.answers(REFS) == {}
        await conn.execute("UPDATE fin_transactions SET status = 'explained', explained_by = 'owner', explanation = 'Продукты',"
                           " explained_at = '2026-12-21' WHERE id = 1")
        found, = (await backlog_answers.answers(REFS)).values()
        assert (found.tx_id, found.explanation, found.tx_ids, found.rest) == (1, "Продукты", [1, 2], None)
        await conn.execute("UPDATE fin_explain_rules SET direction = 'in'")  # правило больше не подходит расходу
        (group, found), = (await backlog_answers.answers(REFS)).items()
        assert found.rest["tx_ids"] == [2] and found.rejected_at is None
        await suggestion_groups.share_answer(group, found)
        offer, = await suggestions.open_list()
        assert offer["payload"]["similar"]["tx_ids"] == [2] and await suggestions.reject(offer["id"])
        found, = (await backlog_answers.answers(REFS)).values()
        assert found.rejected_at and await review_memory.settled_before(["tx:2"], found.rejected_at) == ["tx:2"]
        await conn.execute("UPDATE fin_explain_rules SET direction = NULL")
        await conn.execute("UPDATE fin_transactions SET status = NULL WHERE id = 1")
        await conn.execute("UPDATE fin_transactions SET status = 'explained', explained_by = 'owner' WHERE id = 7")
        after = await backlog_queue.progress(REFS, "aaaaaaaa", NOW)
        assert (after["done"], after["unknown"]) == (1, 0)
        await conn.execute("INSERT INTO fin_accounts VALUES (3, 'mono:second');"
                           "INSERT INTO fin_transactions VALUES (20, 3, 'statement', '2026-01-05 09:00:01+00', '2026-01-05',"
                           " 7, 'UAH', NULL, NULL, '2026-01-06')")
        refs = {*REFS, "mono:second"}
        assert await own_transfer.unreviewed(REFS) == [] and await own_transfer.unreviewed(refs) == [7, 20]
        found = await backlog_queue.progress(refs, "aaaaaaaa", NOW, await own_transfer.unreviewed(refs))
        assert found["reasons"]["transfer"] == 1  # вторая половина новая
        monkeypatch.setattr(transfer_scan, "PAGE", 4)
        scan, seen = await transfer_scan.advance(refs, {}), set()
        while scan.cursor:
            seen |= {*scan.waiting}
            scan = await transfer_scan.advance(refs, {"cursor": scan.cursor})
        assert seen | {*scan.waiting} == {7, 20}
        near = await deps_ledger.opposite(refs, [7, 20], timedelta(hours=2))
        assert [(row["for_id"], row["id"]) for row in near] == [(7, 20), (20, 7)]
        assert await deps_ledger.opposite(refs, [7, 20], timedelta(seconds=0)) == []
        pair = await own_transfer.pair_of({"id": 20, "amount": 7, "currency": "UAH"}, refs)
        assert pair.ids == [7, 20] and pair.evidence()["seconds_apart"] == 1
        assert await own_transfer.propose(pair) == 1 and await own_transfer.propose(pair) == 0
        for one in pair.ids:
            await own_transfer.remember(one, pair, "d:x")
        assert await own_transfer.unreviewed(refs) == []
        offer = next(r for r in await suggestions.open_list() if r["key"] == "transfer:7:20")
        await own_transfer.retract(20, pair)  # у одной половины появилось сильное объяснение: другая разбирается снова
        assert await own_transfer.unreviewed(refs) == [7] and await own_transfer.propose(pair) == 1
        await review_memory.remember("tx:20", "d:x", "done")
        (_, key, ids), = await own_transfer.opened()
        await own_transfer.expire(key, ids)  # пара перестала быть верной: разобранная кодом половина снова новая
        assert await own_transfer.opened() == [] and await review_memory.seen("tx:20") is None
        await review_memory.remember("tx:7", "d:x", "done")
        await own_transfer.remember(20, pair, "d:x")
        assert await own_transfer.propose(pair) == 1
        await own_transfer.remember(7, pair, "d:x")
        offer = next(r for r in await suggestions.open_list() if r["key"] == "transfer:7:20")
        assert await suggestions.reject(offer["id"]) and await own_transfer.unreviewed(refs) == [7]
    finally:
        await engine.dispose()
