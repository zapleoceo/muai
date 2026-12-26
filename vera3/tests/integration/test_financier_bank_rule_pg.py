"""PostgreSQL: операции, которые назвал сам банк, отбираются и сводятся в одно предложение. Данные выдуманы."""
from __future__ import annotations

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


@pytest.mark.asyncio
async def test_bank_texts_on_postgres(db, monkeypatch):  # noqa: F811
    conn, schema = db
    await _apply(conn, schema)
    await conn.execute(TABLES)
    await conn.execute(
        "INSERT INTO fin_plan_items VALUES (1, 5);"
        "UPDATE fin_transactions SET description = 'За просрочення по кредиту' WHERE id IN (3, 4, 5, 9);"
        "INSERT INTO financier_seen SELECT 'tx:' || n, 'd:x', 0, 'done', '2026-12-20' FROM generate_series(1, 8) n")
    engine = create_async_engine(_url().replace("postgresql:", "postgresql+asyncpg:", 1),
                                 connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine)
    for module in (backlog_queue, backlog_reads, deps, *SESSIONS, deps_ledger, st, review_memory, suggestion_groups,
                   suggestions):
        monkeypatch.setattr(module, "get_session", factory.begin)
    try:
        assert await bank_rule.unreviewed(REFS) == [3, 4, 5]  # чужой счёт не входит
        assert (await backlog_queue.progress(REFS, "aaaaaaaa", NOW))["reasons"] == {"bank_rule": 3}
        await suggestions.ask_owner(3, {"question": "Что это?"})
        for tx in await bank_rule.recognised(REFS):
            await bank_rule.remember(tx, await bank_rule.find(tx))
        assert await bank_rule.unreviewed(REFS) == []
        assert await bank_offers.refresh(REFS) == 1 and await bank_offers.refresh(REFS) == 0
        offer, = await suggestions.open_list()
        assert (offer["kind"], offer["payload"]["similar"]["tx_ids"]) == ("explanation", [3, 4])
        await conn.execute("UPDATE financier_suggestions SET status = 'accepted' WHERE id = $1", offer["id"])
        await conn.execute("UPDATE fin_transactions SET description = 'За просрочення по кредиту' WHERE id = 6")
        assert await bank_rule.unreviewed(REFS) == [6]
        await review_memory.remember("bank:6", f"{bank_rule.VERSION}:offer", "done")
        assert await bank_offers.refresh(REFS) == 1 and await bank_offers.refresh(REFS) == 0
        later, = await suggestions.open_list()
        assert (later["key"], later["payload"]["similar"]["tx_ids"]) == (f"{offer['key']}#2", [6])
        assert await suggestions.reject(later["id"]) and await bank_rule.unreviewed(REFS) == [6]
        assert await bank_offers.refresh(REFS) == 0 and await suggestions.open_list() == []
    finally:
        await engine.dispose()
