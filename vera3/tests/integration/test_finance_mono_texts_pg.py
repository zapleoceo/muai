"""PostgreSQL: миграция 121 — тексты Mono в той же строке, updated_at только при изменении, откат."""
from __future__ import annotations

import pytest
from dashboard.console.studio_team import state as st
from test_finance_tables_pg import _migrated, _parity_ok, _sql, _statement
from vera_shared.db.engine import close_engine

MONTH = "k1:2026-12"
OLD = "TIMESTAMP '2020-01-01'"


def _items(**texts) -> dict:
    return {"items": {"s1": {**_statement(1764547200, "2026-12-01", "-10.00", "90.00"), **texts},
                      "s2": _statement(1764633600, "2026-12-02", "25.50", "115.50")}}


async def _rows(conn) -> dict:
    rows = await conn.fetch(f"SELECT *, updated_at > {OLD} AS touched FROM fin_transactions WHERE op_type='statement'")
    return {r["external_hash"]: r for r in rows}


async def _age(conn) -> None:
    await conn.execute(f"UPDATE fin_transactions SET updated_at = {OLD}")


@pytest.mark.asyncio
async def test_texts_fill_the_same_row_and_touch_it_only_on_change(pg_schema_reset):
    conn = await _migrated(pg_schema_reset)
    try:
        before = await _rows(conn)
        await conn.execute("UPDATE fin_transactions SET status='explained', explanation='ответ', category='еда',"
                           " explained_by='owner' WHERE external_hash='mono:s1'")
        # Документ с текстами записан до наката: старое зеркало колонок не заполняет, накат переносит.
        await st.put("finance_mono_month", MONTH, _items(description="Крамниця"))
        assert (await _rows(conn))["mono:s1"]["description"] is None
        await _age(conn)
        for _ in range(2):
            await conn.execute(_sql("121_fin_mono_texts.sql"))
        rows = await _rows(conn)
        assert rows["mono:s1"]["description"] == "Крамниця" and rows["mono:s1"]["counterparty_raw"] is None
        assert rows["mono:s1"]["touched"] and not rows["mono:s2"]["touched"]

        await _age(conn)
        await st.put("finance_mono_month", MONTH, _items(description="Крамниця"))
        assert not any(r["touched"] for r in (await _rows(conn)).values())

        await st.put("finance_mono_month", MONTH, _items(description="Крамниця", counterparty="ТОВ Зразок"))
        rows = await _rows(conn)
        assert rows["mono:s1"]["counterparty_raw"] == "ТОВ Зразок"
        assert rows["mono:s1"]["touched"] and not rows["mono:s2"]["touched"]
        assert {k: r["id"] for k, r in rows.items()} == {k: r["id"] for k, r in before.items()}
        owner = [rows["mono:s1"][k] for k in ("status", "explanation", "category", "explained_by")]
        assert owner == ["explained", "ответ", "еда", "owner"]

        await _age(conn)
        await st.put("finance_mono_month", MONTH, _items(description="Крамниця", counterparty="ТОВ Зразок"))
        assert not any(r["touched"] for r in (await _rows(conn)).values())
        await _parity_ok()

        await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, note TEXT)")
        await conn.execute(_sql("rollback/121_fin_mono_texts.down.sql"))
        await st.put("finance_mono_month", MONTH, _items(description="Крамниця", counterparty="ТОВ Зразок"))
        assert (await _rows(conn))["mono:s1"]["description"] is None
        await _parity_ok()
    finally:
        await conn.close()
        await close_engine()
