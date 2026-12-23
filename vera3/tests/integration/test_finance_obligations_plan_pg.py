"""PostgreSQL: план долга с платежом в месяц заканчивается вместе с остатком (F7). Данные — выдуманные."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from test_finance_obligations_create_pg import URL, _client, _counts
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


@pytest.mark.asyncio
async def test_monthly_debt_without_amounts_is_refused_and_other_kinds_are_not(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    bare = {k: v for k, v in BODY.items() if k not in ("total_amount", "remaining_amount")}
    try:
        async with _client(monkeypatch) as client:
            for change in ({}, {"total_amount": None, "remaining_amount": None},
                           {"schedule": {**BODY["schedule"], "until": "2027-02"}}):
                answer = await client.post(URL, json={**bare, **change})
                assert (answer.status_code, answer.json()["detail"]) == (
                    422, "Для долга с платежом каждый месяц укажите всю сумму"), change
            # Остаток без суммы не принимался и раньше: правило ObligationCreate не изменилось.
            only_left = await client.post(URL, json={**bare, "remaining_amount": "500"})
            assert only_left.status_code == 422 and "укажите и сумму" in only_left.text
            assert await _counts(conn) == (0, 0, 0)

            accepted = [{"total_amount": "300"}, {"schedule": None},
                        {"schedule": {"period": "once", "due_on": "2027-01-15"}},
                        *({"kind": kind} for kind in ("subscription", "salary", "bill", "other"))]
            for number, change in enumerate(accepted):
                answer = await client.post(URL, json={**bare, **change, "origin_ref": f"owner:test-{number}"})
                assert answer.status_code == 201, (change, answer.text)
        plans = [r["amounts"] for r in await conn.fetch(
            "SELECT ARRAY(SELECT p.amount FROM fin_plan_items p WHERE p.obligation_id = o.id ORDER BY p.slot) AS amounts"
            " FROM fin_obligations o ORDER BY o.id")]
        assert plans == [[120, 120, 60], [], [None], *([[120] * 4] * 4)]
    finally:
        await conn.close()
        await close_engine()
