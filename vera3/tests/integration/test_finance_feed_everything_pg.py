"""PostgreSQL: общая история читает операции личного контура вместе с ключом, днём и ссылкой счёта."""
from __future__ import annotations

import pytest
from test_finance_tables_pg import _migrated
from vera_shared.db.engine import close_engine
from vera_shared.finance import feed


@pytest.mark.asyncio
async def test_everything_returns_keys_of_own_accounts_only(pg_schema_reset):
    conn = await _migrated(pg_schema_reset)
    try:
        refs = {r["provider_ref"] for r in await conn.fetch("SELECT provider_ref FROM fin_accounts WHERE source='mono'")}
        rows = await feed.everything(refs)
        assert {r["key"] for r in rows} == {"mono:s1", "mono:s2"}
        assert {r["day"] for r in rows} == {"2026-12-01", "2026-12-02"} and {r["ref"] for r in rows} == refs
        assert await feed.everything(set()) == []
    finally:
        await conn.close()
        await close_engine()
