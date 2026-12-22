"""PostgreSQL: правки владельца на обязательстве (миграция 111), их сохранность и API экрана F7."""
from __future__ import annotations

import os
from decimal import Decimal

import asyncpg
import pytest
from dashboard.console.finance import ledger
from dashboard.console.finance import obligations_import as runner
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from test_finance_obligations_pg import (
    CATALOG,
    OWNER_MIGRATION,
    REFS,
    TODAY,
    _fresh,
    _refs,
    _sql,
)
from vera_shared.db.engine import close_engine
from vera_shared.finance import obligations, plan_repo
from vera_shared.finance import obligations_import as importer
from vera_shared.finance.obligations_owner import edit_obligation

DOWN = "rollback/111_fin_obligation_owner_fields.down.sql"
OBLIGATION = ("SELECT title, terms, remaining_amount, schedule::text, ARRAY(SELECT jsonb_object_keys(owner_fields)"
              " ORDER BY 1) FROM fin_obligations WHERE id = $1")


async def _imported(conn: asyncpg.Connection, monkeypatch) -> tuple[dict, str]:
    monkeypatch.setenv(importer.FLAG, "apply")
    report = await runner.run(apply=True, today=TODAY, refs=_refs)
    return dict(await conn.fetch("SELECT origin_ref, id FROM fin_obligations")), report["batch"]


async def _plan(conn: asyncpg.Connection, ident: int) -> list[tuple]:
    return [tuple(r) for r in await conn.fetch(
        "SELECT slot, amount, status, generated_by FROM fin_plan_items WHERE obligation_id = $1 ORDER BY slot", ident)]


@pytest.mark.asyncio
async def test_migration_111_idempotent_and_rollback_lossless(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    try:
        with_column = await conn.fetchval(CATALOG)
        await conn.execute(_sql(DOWN))
        assert "fin_obligations.owner_fields" not in await conn.fetchval(CATALOG)
        await conn.execute(_sql(OWNER_MIGRATION))
        assert await conn.fetchval(CATALOG) == with_column
        ids, _ = await _imported(conn, monkeypatch)
        assert await edit_obligation(ids["ledger:p1"], {"title": "Моё"}, REFS, TODAY)
        marks = await conn.fetchval("SELECT owner_fields::text FROM fin_obligations WHERE id = $1", ids["ledger:p1"])
        await conn.execute(_sql(DOWN))
        assert await conn.fetchval(CATALOG) != with_column
        assert await conn.fetchval("SELECT owner_fields::text FROM rollback_111.fin_obligation_owner_fields") == marks
        await conn.execute(_sql(OWNER_MIGRATION))
        await conn.execute("UPDATE fin_obligations o SET owner_fields = r.owner_fields"
                           " FROM rollback_111.fin_obligation_owner_fields r WHERE r.id = o.id")
        assert await conn.fetchval("SELECT owner_fields::text FROM fin_obligations WHERE id = $1",
                                   ids["ledger:p1"]) == marks
        with pytest.raises(asyncpg.RaiseError):
            await conn.execute(_sql(DOWN))
        await conn.execute("ROLLBACK")
        assert await conn.fetchval(CATALOG) == with_column
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_owner_edit_survives_reimport_rebuild_payment_and_undo(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    try:
        ids, batch = await _imported(conn, monkeypatch)
        p1, b1 = ids["ledger:p1"], ids["ledger:b1"]
        assert await edit_obligation(p1, {"title": "Моё название", "terms": "договорились",
                                          "remaining_amount": Decimal(100)}, REFS, TODAY)
        edited = tuple(await conn.fetchrow(OBLIGATION, p1))
        assert edited[0] == "Моё название" and edited[4] == ["remaining_amount", "terms", "title"]
        assert await _plan(conn, p1) == [("once", Decimal(100), "overdue", "rule")]
        assert (await runner.run(apply=True, today=TODAY, refs=_refs))["written"] == 0
        await plan_repo.rebuild_plan(p1, TODAY)
        assert tuple(await conn.fetchrow(OBLIGATION, p1)) == edited
        item = await conn.fetchval("SELECT id FROM fin_plan_items WHERE obligation_id = $1", p1)
        for _ in range(2):
            assert await obligations.mark_paid(item, 7, Decimal(40))
        assert await conn.fetchval("SELECT remaining_amount FROM fin_obligations WHERE id = $1", p1) == 60

        paid = await _plan(conn, b1)
        assert await edit_obligation(b1, {"schedule": {"period": "monthly", "day": 5, "start": "2026-11",
                                                       "amount": "50"}}, REFS, TODAY)
        rebuilt = await _plan(conn, b1)
        assert rebuilt[0] == paid[0] and all(row[1] == 50 for row in rebuilt[1:])
        assert (await runner.run(apply=True, today=TODAY, refs=_refs))["written"] == 0
        assert await _plan(conn, b1) == rebuilt

        undone = await obligations.undo_import(batch)
        assert undone["kept"] == sorted([p1, b1]) and undone["deleted"] == 2
        assert tuple(await conn.fetchrow(OBLIGATION, p1))[:3] == ("Моё название", "договорились", Decimal(60))
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_owner_edit_scope_and_validation(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    try:
        ids, _ = await _imported(conn, monkeypatch)
        r1 = ids["ledger:r1"]
        before = tuple(await conn.fetchrow(OBLIGATION, r1))
        assert not await edit_obligation(r1, {"title": "чужое"}, set(), TODAY)
        item = await conn.fetchval("SELECT id FROM fin_plan_items WHERE obligation_id = $1", r1)
        assert not await obligations.edit_plan_item(item, {"amount": Decimal(1)}, set())
        for bad in ({"owner_fields": {}}, {"status": "lost"}, {"schedule": {"period": "weekly"}}, {}):
            with pytest.raises(ValueError):
                await edit_obligation(r1, bad, REFS, TODAY)
        assert tuple(await conn.fetchrow(OBLIGATION, r1)) == before
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_obligations_api_from_tables_to_owner_screen(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    try:
        ids, _ = await _imported(conn, monkeypatch)
        # Пульт читает секреты при импорте; в интеграционном прогоне их задаём сами (как test_inbox_items_pg).
        monkeypatch.setenv("TOKEN_SECRET", os.environ.get("TOKEN_SECRET") or "x" * 64)
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", os.environ.get("TELEGRAM_BOT_TOKEN") or "1:test")
        monkeypatch.setenv("OWNER_TELEGRAM_ID", "1")
        from dashboard.console import actions
        from dashboard.console.finance import obligations_api, scope

        async def refs() -> set[str]:
            return set(REFS)

        monkeypatch.setattr(scope, "confirmed_refs", refs)
        monkeypatch.setattr(ledger, "today", lambda: TODAY)
        app = FastAPI()
        app.include_router(obligations_api.router, prefix="/api/finance")
        app.dependency_overrides[actions.require_same_origin] = lambda: None
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            mine = (await client.get("/api/finance/obligations", params={"direction": "i_owe"})).json()["items"]
            assert [(r["title"], r["remaining_amount"]) for r in mine] == [
                ("Секретный долг p1", "123.45"), ("Секретный долг b1", None)]
            theirs = (await client.get("/api/finance/obligations", params={"direction": "owed_to_me"})).json()
            [salary] = theirs["items"]
            assert (salary["next_due_text"], salary["next_amount"], salary["next_estimate"]) == (
                "крайний срок 28.12.2026", "917.31", True)
            feed = (await client.get("/api/finance/obligations/feed")).json()["items"]
            assert [r["floating"] for r in feed if r["title"] == "Зарплата"] == [True]
            days = [r["due_on"] or r["due_latest"] for r in feed]
            assert days == sorted(days)

            p1 = ids["ledger:p1"]
            await conn.execute(_sql(DOWN))
            old = await client.get("/api/finance/obligations", params={"direction": "i_owe"})
            assert old.status_code == 200
            assert old.json()["items"] == [{**r, "can_edit": False} for r in mine]
            denied = await client.post(f"/api/finance/obligations/{p1}/edit", json={"title": "До обновления"})
            assert denied.status_code == 503
            assert "после обновления хранилища" in denied.json()["detail"]
            assert await conn.fetchval("SELECT title FROM fin_obligations WHERE id = $1", p1) == mine[0]["title"]
            assert (await client.get("/api/finance/obligations/feed")).json()["items"] == feed
            item = feed[0]["id"]
            assert (await client.post(f"/api/finance/obligations/plan/{item}/edit",
                                      json={"due_on": "2027-01-02"})).status_code == 200

            await conn.execute(_sql(OWNER_MIGRATION))
            ok = await client.post(f"/api/finance/obligations/{p1}/edit", json={"title": "Новое"})
            assert ok.status_code == 200
            mine = (await client.get("/api/finance/obligations", params={"direction": "i_owe"})).json()["items"]
            assert (mine[0]["title"], mine[0]["edited"]) == ("Новое", ["title"])
            assert mine[0]["can_edit"] is True
            assert (await client.post(f"/api/finance/obligations/plan/{item}/edit",
                                      json={"due_on": "2027-01-03"})).status_code == 200
            assert await conn.fetchval("SELECT generated_by FROM fin_plan_items WHERE id = $1", item) == "owner"
            for path, body, code in (
                (f"/api/finance/obligations/{10**9}/edit", {"title": "x"}, 404),
                (f"/api/finance/obligations/{p1}/edit", {"schedule": {"period": "weekly"}}, 422),
                (f"/api/finance/obligations/{p1}/edit", {}, 422),
                (f"/api/finance/obligations/{p1}/edit", {"owner_fields": {}}, 422),
                (f"/api/finance/obligations/plan/{10**9}/edit", {"amount": "1"}, 404),
                (f"/api/finance/obligations/plan/{item}/edit", {"due_on": "2027-01-03", "due_text": "x"}, 422),
            ):
                assert (await client.post(path, json=body)).status_code == code, path
    finally:
        await conn.close()
        await close_engine()
