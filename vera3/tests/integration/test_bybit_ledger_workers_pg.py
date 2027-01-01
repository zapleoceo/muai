"""PostgreSQL: два процесса читают историю Bybit, позиция не теряется и не идёт назад. Биржа выдумана."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from dashboard.console.finance import bybit_guard, bybit_ledger, bybit_pay
from test_finance_tables_pg import SCOPE, _migrated, _test_url
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.finance import repo

DAY = bybit_ledger.DAY
NOW = 1_764_657_000_000
START = NOW - 20 * DAY
PAGES = 7
LOG = next(e for e in bybit_ledger.ENDPOINTS if e.key == "transaction_log")


class Exchange:
    """Каждое окно — PAGES страниц по две строки, id зависят только от окна и страницы."""

    async def query(self, path, **params):
        page = int(params.get("cursor") or 0)
        await asyncio.sleep(0.005)
        rows = [{"id": f"{params['startTime']}-{page}-{i}", "transactionTime": str(params["startTime"] + page),
                 "change": "1", "currency": "USDT"} for i in range(2)]
        return {"list": rows, "nextPageCursor": str(page + 1) if page + 1 < PAGES else ""}


async def _prepare(pg_schema_reset, monkeypatch):
    conn = await _migrated(pg_schema_reset)
    monkeypatch.setattr(bybit_ledger, "PAUSE", 0)
    monkeypatch.setattr(bybit_ledger, "MAX_PAGES", 3)
    account = await repo.bybit_account(SCOPE)
    await repo.save_position("bybit", SCOPE, LOG.key, repo.SyncPosition(cursor_ms=START))
    return conn, account


async def _stored(conn, account: int) -> set[str]:
    rows = await conn.fetch("SELECT external_hash FROM fin_transactions WHERE account_id=$1", account)
    return {r["external_hash"].split(":", 1)[1] for r in rows if r["external_hash"].endswith(("-0", "-1"))}


@pytest.mark.asyncio
@pytest.mark.parametrize("one_reader", [True, False], ids=["key lock", "position check alone"])
async def test_two_workers_finish_the_history_without_lost_or_regressed_position(
        pg_schema_reset, monkeypatch, one_reader):
    conn, account = await _prepare(pg_schema_reset, monkeypatch)
    if not one_reader:  # даже без блокировки ключа позицию защищает сверка rev
        monkeypatch.setattr(bybit_guard, "hold", lambda scope, wait_s=0: nullcontext())
    history, yields = [], []
    save = repo.save_position

    async def saved(source, scope, endpoint, new):
        result = await save(source, scope, endpoint, new)
        if result:
            history.append((result.rev, result.cursor_ms, result.resume))
        return result

    monkeypatch.setattr(repo, "save_position", saved)

    async def worker():
        for _ in range(400):
            position = await repo.sync_position("bybit", SCOPE, LOG.key)
            if not position.resume and position.cursor_ms == NOW - bybit_ledger.OVERLAP:
                return
            try:
                await bybit_ledger._endpoint(Exchange(), SCOPE, account, LOG, NOW)
            except bybit_guard.Busy:
                yields.append(1)
                await asyncio.sleep(0.003)
        pytest.fail("история не дочитана")

    try:
        async with asyncio.timeout(60):
            await asyncio.gather(worker(), worker())
        assert yields  # процессы действительно пересеклись
        revs = [rev for rev, _, _ in history]
        assert len(set(revs)) == len(revs)  # каждое сохранение выиграл ровно один
        moves = [cursor for _, cursor, _ in sorted(history, key=lambda move: move[0])]
        assert moves == sorted(moves)
        windows, start = [], START
        while start < NOW - bybit_ledger.OVERLAP:
            windows.append(start)
            end = min(start + LOG.span, NOW)
            start = max(start, min(end, NOW - bybit_ledger.OVERLAP))
        expected = {f"{w}-{page}-{i}" for w in windows for page in range(PAGES) for i in range(2)}
        assert expected <= await _stored(conn, account)
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_late_worker_cannot_move_the_position_back(pg_schema_reset, monkeypatch):
    conn, account = await _prepare(pg_schema_reset, monkeypatch)
    try:
        stale = await repo.sync_position("bybit", SCOPE, LOG.key)
        while (await repo.sync_position("bybit", SCOPE, LOG.key)).cursor_ms == START:
            await bybit_ledger._endpoint(Exchange(), SCOPE, account, LOG, NOW)
        current = await repo.sync_position("bybit", SCOPE, LOG.key)
        assert await repo.save_position("bybit", SCOPE, LOG.key, replace(stale, cursor_ms=START + 1)) is None
        assert await repo.sync_position("bybit", SCOPE, LOG.key) == current
        window = bybit_ledger._open(LOG, stale.cursor_ms, NOW)
        with pytest.raises(bybit_guard.Busy):
            await bybit_ledger._pages(Exchange(), SCOPE, account, LOG, replace(stale, resume=window))
        assert await repo.sync_position("bybit", SCOPE, LOG.key) == current
        await repo.record_sync("bybit", SCOPE, LOG.key, repo.SyncResult(ok=True, cursor_ms=START))
        assert (await repo.sync_position("bybit", SCOPE, LOG.key)) == current  # отчёт прохода тоже не откатывает
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_long_window_resumes_from_the_database_without_duplicates(pg_schema_reset, monkeypatch):
    conn, account = await _prepare(pg_schema_reset, monkeypatch)
    try:
        await bybit_ledger._endpoint(Exchange(), SCOPE, account, LOG, NOW)
        await close_engine()  # перезапуск: в памяти ничего не осталось
        await init_engine(_test_url())
        position = await repo.sync_position("bybit", SCOPE, LOG.key)
        assert position.resume["token"] == "3" and position.cursor_ms == START
        first = await _stored(conn, account)
        await repo.save_position("bybit", SCOPE, LOG.key, replace(  # сбой после записи страницы: страница повторится
            position, resume={**position.resume, "token": "2"}))
        await bybit_ledger._endpoint(Exchange(), SCOPE, account, LOG, NOW)
        assert len(first) == 6 and len(await _stored(conn, account)) == 10
        count = await conn.fetchval("SELECT count(*) - count(DISTINCT external_hash) FROM fin_transactions"
                                    " WHERE account_id=$1", account)
        assert count == 0
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_unconfirmed_history_is_visible_to_readers_until_the_list_is_read_whole(pg_schema_reset, monkeypatch):
    conn, account = await _prepare(pg_schema_reset, monkeypatch)
    spec = next(e for e in bybit_ledger.ENDPOINTS if e.key == "exchange")
    monkeypatch.setattr(bybit_ledger.bybit, "account_scope", lambda: SCOPE)
    lost = [True]

    class Orders:
        async def query(self, path, **params):
            page = int(params.get("cursor") or 0)
            if page == 3 and lost and "fromCoin" not in params and "toCoin" not in params:
                raise bybit_ledger.bybit.BybitError(path, 10001, "invalid cursor")
            row = {"exchangeTxId": f"x{page}", "createdTime": "1764000000", "fromCoin": "BTC", "toCoin": "USDT",
                   "fromAmount": "1", "toAmount": "2"}
            return {"orderBody": [row], "nextPageCursor": str(page + 1) if page < 3 else ""}

    async def state() -> dict:
        result = await bybit_ledger._guarded(Orders(), SCOPE, account, spec, NOW)
        await repo.record_sync("bybit", SCOPE, spec.key, result)
        return next(e for e in await bybit_ledger.completeness() if e["endpoint"] == "exchange")

    try:
        assert {e["state"] for e in await bybit_ledger.completeness()} == {"not_read", "reading"}
        assert (await state())["state"] == "reading"
        for _ in range(6):
            assert await state() == {"endpoint": "exchange", "state": "unconfirmed", "through": None}
        assert await conn.fetchval("SELECT last_ok_at IS NULL OR cursor_ms IS NULL FROM fin_sync_state"
                                   " WHERE endpoint='exchange'")
        assert await conn.fetchval("SELECT count(*) FROM fin_transactions WHERE op_type='convert'"
                                   " AND account_id=$1", account) == 4  # фильтр по монете дочитал список
        await conn.execute("DELETE FROM fin_transactions WHERE op_type='convert'")
        lost.clear()
        monkeypatch.setattr(bybit_ledger, "MAX_PAGES", 10)
        assert (await state())["through"] is not None
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_funding_pay_evidence_stays_out_of_postings_and_is_scope_bound(pg_schema_reset, monkeypatch):
    conn, account = await _prepare(pg_schema_reset, monkeypatch)
    monkeypatch.setattr(bybit_ledger.bybit, "account_scope", lambda: SCOPE)
    spec = next(e for e in bybit_ledger.ENDPOINTS if e.key == "funding_pay")
    await repo.save_position("bybit", SCOPE, spec.key, repo.SyncPosition(cursor_ms=NOW - DAY))
    purchase = {"showBusiType": "fundingAccountRecordBybitpay", "showBusiTypeEn": "Bybit Pay",
                "descriptionEn": "Purchase", "ioDirection": "O", "currcCursor": "fixture-pay",
                "currency": "USDT", "txnAmt": "8.125", "createTime": str(NOW // 1000 - 20)}
    earn = {**purchase, "showBusiType": "fundingAccountRecordEarn", "showBusiTypeEn": "Earn",
            "descriptionEn": "Redemption", "ioDirection": "I", "currcCursor": "fixture-earn"}
    class Funding:
        async def query(self, path, **params):
            return {"list": [purchase, earn, purchase]}
    try:
        statement = ("SELECT external_hash, op_type, amount, currency FROM fin_transactions"
                     " WHERE account_id=$1 ORDER BY external_hash")
        before = {r["external_hash"]: r for r in await conn.fetch(statement, account)}
        postings_before = await conn.fetchval("SELECT count(*) FROM fin_postings WHERE account_id=$1", account)
        assert postings_before == 1  # migration fixture already mirrors one card payment
        result = await bybit_ledger._endpoint(Funding(), SCOPE, account, spec, NOW)
        assert result.ok
        await bybit_ledger._endpoint(Funding(), SCOPE, account, spec, NOW + 60000)
        stored = {r["external_hash"]: r for r in await conn.fetch(statement, account)}
        assert {key: stored[key] for key in before} == before
        row, = (r for key, r in stored.items() if key not in before)
        assert row["op_type"] == "transaction_log" and row["amount"] == Decimal("-8.125") and row["currency"] == "USDT"
        assert await conn.fetchval("SELECT count(*) FROM fin_postings WHERE account_id=$1", account) == postings_before
        key = bybit_pay.KEY + row["external_hash"].removeprefix(bybit_pay.PREFIX)
        candidate = await bybit_pay.proposal(key)
        assert candidate["classification"] == "unverified" and candidate["kind"] == "unknown"
        assert Decimal(candidate["amount"]) == Decimal("8.125") and candidate["currency"] == "USDT"
        assert "fixture-pay" not in str(candidate) and "status" not in candidate
        month = datetime.fromtimestamp(NOW / 1000, UTC).strftime("%Y-%m")
        page = {"items": [], "channels": [], "coverage": []}
        await bybit_pay.append_review(page, month, [], SCOPE)
        assert [item["id"] for item in page["items"]] == [key]
        archived = {"items": [], "channels": [], "coverage": []}
        await bybit_pay.append_review(archived, month, [{**candidate, "archived": True, "reopened": False}], SCOPE)
        assert not archived["items"]
        monkeypatch.setattr(bybit_ledger.bybit, "account_scope", lambda: "another-scope")
        assert await bybit_pay.proposal(key) is None
        assert await conn.fetchval("SELECT count(*) FROM fin_postings WHERE account_id=$1", account) == postings_before
    finally:
        await conn.close()
        await close_engine()
