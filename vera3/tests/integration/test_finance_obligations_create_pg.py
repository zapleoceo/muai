"""PostgreSQL: владелец заводит новое обязательство (POST /obligations, F7). Данные — выдуманные."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from decimal import Decimal

import asyncpg
import pytest
from dashboard.console.finance import ledger
from dashboard.console.finance import obligations_import as runner
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from test_finance_obligations_pg import REFS, TODAY, _fresh, _refs, _sql
from vera_shared.db.engine import close_engine
from vera_shared.finance import obligations, plan_repo
from vera_shared.finance import obligations_import as importer
from vera_shared.finance.obligations import ObligationDraft

DOWN_111 = "rollback/111_fin_obligation_owner_fields.down.sql"
URL = "/api/finance/obligations"
BODY = {"direction": "i_owe", "kind": "debt", "title": "Долг Ивану за велосипед", "currency": "usd",
        "total_amount": "300", "remaining_amount": "200", "terms": "по 100 в месяц",
        "schedule": {"period": "monthly", "day": 20, "start": "2026-12", "amount": "100"},
        "origin_ref": "owner:test-bike"}
OBLIGATION = ("SELECT direction, kind, title, currency, total_amount, remaining_amount, terms, schedule::text,"
              " status, source, scope_ref, origin_ref, import_batch, owner_fields::text, updated_at"
              " FROM fin_obligations WHERE id = $1")
# Деньги и правила, которые создание не трогает: операции, связи, остатки, счета, записи KV-зеркала, F5.
UNTOUCHED = ("fin_accounts", "fin_transactions", "fin_tx_links", "fin_balances", "fin_records", "fin_explain_rules")


async def _event(conn: asyncpg.Connection, key: str, *, project: str | None = "personal",
                 status: str = "done") -> int:
    return await conn.fetchval(
        "INSERT INTO events (source, source_event_id, category, content_text, entity_hints, occurred_at,"
        " received_at, triage_status, project) VALUES ('telegram', $1, 'message', $2, '[]', now(), now(), $3, $4)"
        " RETURNING id", key, "Договорились: верну 300 USD частями", status, project)


async def _counts(conn: asyncpg.Connection) -> tuple[int, int, int]:
    return tuple(await conn.fetchrow(
        "SELECT (SELECT count(*) FROM fin_obligations), (SELECT count(*) FROM fin_obligation_sources),"
        " (SELECT count(*) FROM fin_plan_items)"))


async def _untouched(conn: asyncpg.Connection) -> dict:
    found = {}
    for table in UNTOUCHED:
        if await conn.fetchval("SELECT to_regclass($1)", table):
            found[table] = [tuple(r) for r in await conn.fetch(f"SELECT * FROM {table} ORDER BY 1")]
    return found


@asynccontextmanager
async def _client(monkeypatch):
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
        yield client


@pytest.mark.asyncio
async def test_create_writes_obligation_sources_and_plan_only(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    try:
        # Счёт уже завело зеркало 095 из данных _seed.
        account = await conn.fetchval("SELECT id FROM fin_accounts WHERE external_hash = 'mono:k1'")
        tx = await conn.fetchval("INSERT INTO fin_transactions (account_id, external_hash, op_type, at, day, amount,"
                                 " currency) VALUES ($1, 'tx-test-1', 'statement', now(), $2, -100, 'USD') RETURNING id",
                                 account, TODAY)
        event = await _event(conn, "e-ok")
        await conn.execute("INSERT INTO fin_tx_links (tx_id, event_id, kind) VALUES ($1, $2, 'message')", tx, event)
        money = await _untouched(conn)
        async with _client(monkeypatch) as client:
            created = await client.post(URL, json={**BODY, "event_ids": [event]})
            assert created.status_code == 201, created.text
            assert created.json()["created"] is True
            ident = created.json()["id"]
            row = await conn.fetchrow(OBLIGATION, ident)
            assert (row["direction"], row["kind"], row["title"], row["currency"], row["status"], row["source"],
                    row["scope_ref"], row["origin_ref"], row["import_batch"]) == (
                "i_owe", "debt", "Долг Ивану за велосипед", "USD", "active", "owner", "manual:self",
                "owner:test-bike", None)
            assert (row["total_amount"], row["remaining_amount"]) == (Decimal(300), Decimal(200))
            marks = await conn.fetchval("SELECT ARRAY(SELECT jsonb_object_keys(owner_fields) ORDER BY 1)"
                                        " FROM fin_obligations WHERE id = $1", ident)
            assert marks == ["kind", "remaining_amount", "schedule", "terms", "title", "total_amount"]
            assert [tuple(r) for r in await conn.fetch(
                "SELECT event_id, excerpt FROM fin_obligation_sources WHERE obligation_id = $1", ident)] == [
                (event, "Договорились: верну 300 USD частями")]
            # Остаток 200 распределён правилом: два платежа по 100; прошлых оплат строками нет.
            plan = [tuple(r) for r in await conn.fetch(
                "SELECT slot, amount, status, generated_by, tx_id FROM fin_plan_items WHERE obligation_id = $1"
                " ORDER BY slot", ident)]
            assert plan == [("2026-12", Decimal(100), "planned", "rule", None),
                            ("2027-01", Decimal(100), "planned", "rule", None)]
            assert await _untouched(conn) == money

            listed = (await client.get(URL, params={"direction": "i_owe"})).json()["items"]
            mine = [r for r in listed if r["id"] == ident]
            assert mine and (mine[0]["source"], mine[0]["remaining_amount"]) == ("owner", "200")

            # Повторный перенос из календаря запись владельца не трогает, пересчёт план не дублирует.
            monkeypatch.setenv(importer.FLAG, "apply")
            await runner.run(apply=True, today=TODAY, refs=_refs)
            await plan_repo.rebuild_plan(ident, TODAY)
            assert tuple(await conn.fetchrow(OBLIGATION, ident)) == tuple(row)
            assert len(await conn.fetch("SELECT 1 FROM fin_plan_items WHERE obligation_id = $1", ident)) == 2
            # Остаток после оплаты считается от значения владельца: 200 − 100.
            item = await conn.fetchval("SELECT id FROM fin_plan_items WHERE obligation_id = $1 AND slot = '2026-12'",
                                       ident)
            assert await obligations.mark_paid(item, tx, Decimal(100))
            assert await conn.fetchval("SELECT remaining_amount FROM fin_obligations WHERE id = $1", ident) == 100
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_repeat_returns_same_record_and_key_conflict_is_409(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    try:
        async with _client(monkeypatch) as client:
            first = await client.post(URL, json=BODY)
            assert first.status_code == 201
            ident = first.json()["id"]
            row, counts = tuple(await conn.fetchrow(OBLIGATION, ident)), await _counts(conn)
            again = await client.post(URL, json={**BODY, "currency": "USD", "title": "  Долг Ивану за велосипед "})
            assert (again.status_code, again.json()) == (200, {"ok": True, "id": ident, "created": False})
            for change in ({"title": "Другой долг"}, {"remaining_amount": "150"}, {"direction": "owed_to_me"},
                           {"schedule": None}, {"event_ids": [await _event(conn, "e-late")]}):
                clash = await client.post(URL, json={**BODY, **change})
                assert clash.status_code == 409, change
            assert tuple(await conn.fetchrow(OBLIGATION, ident)) == row
            assert await _counts(conn) == counts
            # Ключи переноса из календаря ручной записи не достаются.
            assert (await client.post(URL, json={**BODY, "origin_ref": "ledger:p1"})).status_code == 422
            assert await _counts(conn) == counts
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_foreign_scope_is_never_returned_or_changed(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    try:
        foreign, _ = await obligations.upsert_obligation(ObligationDraft(
            direction="i_owe", kind="debt", title="Чужая запись", currency="UAH", scope_ref="mono:k2",
            source="owner", origin_ref="owner:foreign"), {"mono:k2"})
        before, counts = tuple(await conn.fetchrow(OBLIGATION, foreign)), await _counts(conn)
        async with _client(monkeypatch) as client:
            same_key = await client.post(URL, json={**BODY, "origin_ref": "owner:foreign"})
            assert same_key.status_code == 409 and "Чужая" not in same_key.text
            exact = await client.post(URL, json={"direction": "i_owe", "kind": "debt", "title": "Чужая запись",
                                                 "currency": "UAH", "origin_ref": "owner:foreign"})
            assert exact.status_code == 409 and str(foreign) not in exact.text
            for field in ({"scope_ref": "mono:k2"}, {"source": "migration"}, {"import_batch": "f7-x"}):
                assert (await client.post(URL, json={**BODY, **field})).status_code == 422
        assert tuple(await conn.fetchrow(OBLIGATION, foreign)) == before
        assert await _counts(conn) == counts
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_invalid_amounts_currency_and_schedule_are_422(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    try:
        async with _client(monkeypatch) as client:
            for change in ({"remaining_amount": "300.01"}, {"total_amount": None}, {"total_amount": "-1"},
                           {"currency": "U$D"}, {"currency": "1US"}, {"currency": ""},
                           {"schedule": {"period": "weekly"}}, {"schedule": {"period": "once", "due_on": "завтра"}},
                           {"schedule": {"period": "monthly", "day": 40, "start": "2026-12"}},
                           {"schedule": {"period": "monthly", "day": 1, "start": "1900-01", "amount": "1"},
                            "total_amount": None, "remaining_amount": None, "kind": "subscription"},
                           {"title": " "}, {"origin_ref": "пробел внутри"}, {"direction": "both"}):
                answer = await client.post(URL, json={**BODY, **change})
                assert answer.status_code == 422, change
            assert "Остаток не может быть больше суммы" in (
                await client.post(URL, json={**BODY, "remaining_amount": "301"})).text
        assert await _counts(conn) == (0, 0, 0)
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_hidden_foreign_or_missing_event_rolls_back_everything(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    try:
        good = await _event(conn, "e-good")
        hidden = await _event(conn, "e-hidden", status="hidden")
        work = await _event(conn, "e-work", project="veranda")
        untriaged = await _event(conn, "e-new", project=None)
        async with _client(monkeypatch) as client:
            for events in ([hidden], [work], [untriaged], [10**9], [good, hidden]):
                answer = await client.post(URL, json={**BODY, "event_ids": events})
                assert answer.status_code == 422, events
                assert "не отмечено личным" in answer.json()["detail"] and "в условиях" in answer.json()["detail"]
                assert "Договорились" not in answer.text
                assert await _counts(conn) == (0, 0, 0)
            # Тот же ключ после отказа свободен: отказ ничего не оставил.
            assert (await client.post(URL, json={**BODY, "event_ids": [good]})).status_code == 201
            assert await _counts(conn) == (1, 1, 2)
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_failure_while_building_plan_rolls_back_obligation_and_sources(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    real = plan_repo.rebuild_plan

    async def broken(obligation_id: int, today, *, session=None) -> dict[str, int]:
        await real(obligation_id, today, session=session)
        raise ConnectionError("обрыв после плана")

    try:
        event = await _event(conn, "e-ok")
        async with _client(monkeypatch) as client:
            monkeypatch.setattr(plan_repo, "rebuild_plan", broken)
            with pytest.raises(ConnectionError):
                await client.post(URL, json={**BODY, "event_ids": [event]})
            assert await _counts(conn) == (0, 0, 0)
            monkeypatch.setattr(plan_repo, "rebuild_plan", real)
            assert (await client.post(URL, json={**BODY, "event_ids": [event]})).status_code == 201
            assert await _counts(conn) == (1, 1, 2)
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_create_before_migration_111_is_503_and_writes_nothing(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    try:
        await conn.execute(_sql(DOWN_111))
        async with _client(monkeypatch) as client:
            answer = await client.post(URL, json=BODY)
            assert answer.status_code == 503 and "после обновления хранилища" in answer.json()["detail"]
        assert await _counts(conn) == (0, 0, 0)
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_confirmed_subscription_account_survives_creation_and_edit(pg_schema_reset, monkeypatch):
    conn, _ = await _fresh(pg_schema_reset)
    account = "a" * 64
    replacement = "b" * 64

    async def read(**kwargs):
        return {"account_options": [{"id": ident, "currency": "USD", "owner": "self"}
                                    for ident in (account, replacement)]}

    body = {"direction": "i_owe", "kind": "subscription", "title": "Синтетическая подписка",
            "currency": "USD", "origin_ref": "owner:synthetic-account",
            "terms": "Подтверждено: ежемесячный платёж",
            "schedule": {"period": "monthly", "day": 15, "start": "2027-01", "amount": "12",
                         "account_id": account, "estimate": True}}
    try:
        money = await _untouched(conn)
        async with _client(monkeypatch) as client:
            from dashboard.console.finance import obligations_api

            monkeypatch.setattr(obligations_api.overview, "read", read)
            first = await client.post(URL, json=body)
            assert first.status_code == 201, first.text
            ident = first.json()["id"]
            assert (await client.post(URL, json=body)).status_code == 200
            [row] = (await client.get(URL, params={"direction": "i_owe"})).json()["items"]
            assert row["schedule"] == body["schedule"]
            feed = (await client.get(URL + "/feed")).json()["items"]
            assert feed and all(p["schedule"]["account_id"] == account and p["amount_is_estimate"] for p in feed)
            changed = {**body["schedule"], "account_id": replacement}
            assert (await client.post(f"{URL}/{ident}/edit", json={"schedule": changed})).status_code == 200
            assert all(p["schedule"]["account_id"] == replacement
                       for p in (await client.get(URL + "/feed")).json()["items"])
            denied = await client.post(f"{URL}/{ident}/edit", json={"schedule": {**changed, "account_id": "c" * 64}})
            assert denied.status_code == 422
        assert await _untouched(conn) == money
    finally:
        await conn.close()
        await close_engine()
