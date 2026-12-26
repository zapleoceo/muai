"""PostgreSQL: миграция 130 — владелец счетов Mono из настройки подключения, синхронизация его не возвращает, откат."""
from __future__ import annotations

import pytest
from dashboard.console.finance import mono_owner
from dashboard.console.studio_team import state as st
from sqlalchemy import text
from test_finance_tables_pg import _migrated, _parity_ok, _sql, _statement
from vera_shared.db.engine import close_engine, get_session
from vera_shared.finance import explain_write


async def _owners(conn) -> dict:
    rows = await conn.fetch("SELECT provider_ref, owner FROM fin_accounts WHERE source = 'mono'")
    return {r["provider_ref"]: r["owner"] for r in rows}


async def _sync() -> None:
    """Обычная запись синхронизации: документ подключения и месяц выписки."""
    await st.put("finance_mono", "mother", {**(await st.require("finance_mono", "mother")), "last": 1764633600})
    await st.put("finance_mono_month", "k2:2026-12", {"items": {"z1": _statement(1764547200, "2026-12-01", "-7.00", "3.00")}})


async def _live() -> set[str]:
    async with get_session() as s:
        await s.execute(text(explain_write.LOCK_SCOPE))
        return set(await s.scalars(text(
            f"SELECT a.provider_ref FROM fin_accounts a WHERE a.source = 'mono' AND {explain_write._live('a', 'postgresql')}")))


@pytest.mark.asyncio
async def test_owner_follows_the_connection_setting(pg_schema_reset):
    conn = await _migrated(pg_schema_reset)
    try:
        for name, key in (("mother", "k2"), ("guest", "k3")):
            await st.put("finance_mono", name, {"accounts": {key: {"account": name, "currency": "UAH", "active": True}}})
        await conn.execute(_sql("122_fin_mono_texts.sql"))
        before = {"mono:k1": "self", "mono:k2": "mother", "mono:k3": "guest"}
        await conn.execute(_sql("130_fin_mono_owner.sql"))
        assert await _owners(conn) == before and await _live() == {"mono:k1"}

        await mono_owner.assign("mother", True)
        await _sync()
        own = {**before, "mono:k2": "self"}
        assert await _owners(conn) == own and await _live() == {"mono:k1", "mono:k2"}
        await _parity_ok()

        await conn.execute("UPDATE fin_accounts SET owner = 'mother' WHERE provider_ref = 'mono:k2'")
        await conn.execute(_sql("130_fin_mono_owner.sql"))  # настройка поставлена раньше наката
        assert await _owners(conn) == own

        await mono_owner.assign("mother", False)
        assert await _owners(conn) == before and await _live() == {"mono:k1"}
        await mono_owner.assign("mother", True)
        await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, note TEXT)")
        await conn.execute(_sql("rollback/130_fin_mono_owner.down.sql"))
        await _sync()
        assert await _owners(conn) == before
        await _parity_ok()
    finally:
        await conn.close()
        await close_engine()
