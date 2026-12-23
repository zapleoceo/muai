"""PostgreSQL: план долга с платежом в месяц заканчивается вместе с остатком (F7). Данные — выдуманные."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from test_finance_obligations_create_pg import URL, _client
from test_finance_obligations_pg import _fresh
from vera_shared.db.engine import close_engine
from vera_shared.finance import plan_repo

BODY = {"direction": "owed_to_me", "kind": "debt", "title": "Долг Ивана за лодку", "currency": "USD",
        "total_amount": "900", "remaining_amount": "500", "origin_ref": "owner:test-boat",
        "schedule": {"period": "monthly", "day": 25, "start": "2026-12", "amount": "120"}}


@pytest.mark.asyncio
async def test_monthly_debt_plan_stops_when_remaining_is_covered(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)

    async def plan(ident: int) -> list[tuple[str, Decimal]]:
        return [tuple(r) for r in await conn.fetch(
            "SELECT slot, amount FROM fin_plan_items WHERE obligation_id = $1 AND status <> 'cancelled'"
            " ORDER BY slot", ident)]

    try:
        async with _client(monkeypatch) as client:
            created = await client.post(URL, json=BODY)
            assert created.status_code == 201, created.text
            ident = created.json()["id"]
            [row] = (await client.get(URL, params={"direction": "owed_to_me"})).json()["items"]
        assert (row["kind"], row["total_amount"], row["remaining_amount"]) == ("debt", "900", "500")
        # Горизонт — три месяца вперёд, поэтому пятый платёж появится при пересчёте в январе.
        full = [("2026-12", Decimal(120)), ("2027-01", Decimal(120)), ("2027-02", Decimal(120)),
                ("2027-03", Decimal(120)), ("2027-04", Decimal(20))]
        assert await plan(ident) == full[:4]
        for today in (date(2027, 1, 19), date(2027, 12, 19)):
            await plan_repo.rebuild_plan(ident, today)
            assert await plan(ident) == full
    finally:
        await conn.close()
        await close_engine()
