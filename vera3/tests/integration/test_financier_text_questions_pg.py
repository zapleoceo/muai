"""PostgreSQL: операции без контрагента получают предложение или один вопрос на группу. Данные выдуманы."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime

import pytest
from dashboard.console.financier import (
    backlog_queue,
    backlog_reads,
    bank_offers,
    bank_rule,
    deps,
    deps_ledger,
    review_memory,
    suggestion_groups,
    suggestions,
    text_questions,
    text_scan,
)
from dashboard.console.studio_team import state as st
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_financier_backlog_pg import REFS, SESSIONS, TABLES
from test_financier_runs_migration_pg import (  # noqa: F401 — фикстура схемы
    _apply,
    _url,
    db,
)

NOW = datetime(2026, 12, 22, 12, 0)
VERSION = "aaaaaaaa"


@pytest.mark.asyncio
async def test_text_questions_on_postgres(db, monkeypatch):  # noqa: F811
    conn, schema = db
    await _apply(conn, schema)
    await conn.execute(TABLES)
    await conn.execute(
        "UPDATE fin_transactions SET description = 'Покупка по карте · Bybit' WHERE id BETWEEN 3 AND 6;"
        "UPDATE fin_transactions SET amount = -5 WHERE id BETWEEN 3 AND 5;"
        "UPDATE fin_transactions SET description = 'Зразок' WHERE id = 7;"
        "UPDATE fin_transactions SET description = 'Скасування. Зразок', amount = 7 WHERE id = 8;"
        "INSERT INTO financier_seen SELECT 'tx:' || n, 'd:x', 0, 'done', '2026-12-20' FROM generate_series(1, 8) n")
    engine = create_async_engine(_url().replace("postgresql:", "postgresql+asyncpg:", 1),
                                 connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine)
    for module in (backlog_queue, backlog_reads, deps, *SESSIONS, deps_ledger, st, review_memory, suggestion_groups,
                   suggestions):
        monkeypatch.setattr(module, "get_session", factory.begin)

    async def opened():
        return sorted(await suggestions.open_list(), key=lambda row: row["id"])

    try:
        assert await bank_rule.unreviewed(REFS) == [8]
        tx, = await bank_rule.recognised(REFS)
        await bank_rule.remember(tx, await bank_rule.find(tx))
        assert await bank_offers.refresh(REFS) == 1
        offer, = await opened()
        assert offer["payload"]["evidence"] == {"purchase_tx_id": 7, "purchase_day": "2026-01-05"}
        assert (await text_questions.refresh(REFS, VERSION, NOW)).new == 3
        assert (await text_questions.refresh(REFS, VERSION, NOW)).new == 0
        _, same, mixed, payee = await opened()
        assert same["payload"]["tx_ids"] == [3, 4, 5] and mixed["payload"]["tx_ids"] == [6]
        assert payee["payload"]["tx_ids"] == [7]
        found = await backlog_queue.progress(REFS, VERSION, NOW)
        assert (found["unknown"], found["asked"], found["left"]) == (8, 6, 0)
        await conn.execute("UPDATE fin_transactions SET status = 'explained', explained_by = 'owner', explanation = 'Проезд',"
                           " explained_at = '2026-12-21' WHERE id = 3")
        assert await suggestions.reject(payee["id"])
        for _ in range(2):
            assert (await text_questions.refresh(REFS, VERSION, NOW)).new == 0
            assert [row["kind"] for row in await opened()] == ["explanation", "question", "question"]
            left = next(row for row in await opened() if row["key"] == f"{same['key']}#2")
            assert (await conn.fetchrow("SELECT status, decided_by FROM financier_suggestions WHERE id = $1", same["id"])
                    )["decided_by"] == "financier:revision"
            assert await bank_rule.unreviewed(REFS, [8]) == []
            assert left["payload"]["tx_ids"] == [4, 5] and "similar" not in left["payload"]  # ответ об одной покупке не общий
        await conn.execute("UPDATE fin_transactions SET description = 'Зразок Два' WHERE id BETWEEN 3 AND 5")
        await text_questions.refresh(REFS, VERSION, NOW)
        assert all(row["payload"].get("source") != "owner_answer" for row in await opened())
        assert [4, 5] in [row["payload"].get("tx_ids") for row in await opened()]  # ответ о 3 остаётся своей операции
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_two_passes_at_once_ask_each_question_once(db, monkeypatch):  # noqa: F811
    conn, schema = db
    await _apply(conn, schema)
    await conn.execute(TABLES)
    await conn.execute(
        "UPDATE fin_transactions SET description = 'Покупка по карте · Bybit' WHERE id BETWEEN 3 AND 6;"
        "UPDATE fin_transactions SET amount = -5 WHERE id BETWEEN 3 AND 5;"
        "UPDATE fin_transactions SET description = 'Зразок' WHERE id = 7;"
        "INSERT INTO financier_seen SELECT 'tx:' || n, 'd:x', 0, 'done', '2026-12-20' FROM generate_series(1, 8) n")
    engine = create_async_engine(_url().replace("postgresql:", "postgresql+asyncpg:", 1),
                                 connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine)
    for module in (backlog_queue, backlog_reads, deps, *SESSIONS, deps_ledger, st, review_memory, suggestion_groups,
                   suggestions):
        monkeypatch.setattr(module, "get_session", factory.begin)
    monkeypatch.setattr(st, "_local_lock", asyncio.Lock)  # как в двух процессах: общий замок только в базе
    read, second_read, first_saved = text_scan.read, asyncio.Event(), asyncio.Event()
    reads = []

    async def staged(*args):
        view = await read(*args)
        reads.append(view)
        if len(reads) == 1:  # без общего замка второй проход успевает прочитать до записи первого
            with suppress(TimeoutError):
                await asyncio.wait_for(second_read.wait(), 2)
        else:
            second_read.set()
            await asyncio.wait_for(first_saved.wait(), 10)
        return view

    async def one_pass():
        found = await text_questions.refresh(REFS, VERSION, NOW)
        first_saved.set()
        return found.new

    monkeypatch.setattr(text_scan, "read", staged)
    try:
        assert sorted(await asyncio.gather(one_pass(), one_pass())) == [0, 3] and len(reads) == 2
        rows = await conn.fetch("SELECT key, status FROM financier_suggestions WHERE kind = 'question'")
        assert len(rows) == 3 and all(row["status"] == "open" and "#" not in row["key"] for row in rows)
    finally:
        await engine.dispose()
