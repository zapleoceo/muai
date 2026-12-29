"""PostgreSQL: миграции 094-095 — перенос Финансов из KV, зеркало записи и удаления, сверка, репозиторий."""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import asyncpg
import pytest
from dashboard.console.finance import bybit_ops, poster_review
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.finance import deposit_repo, repo
from vera_shared.finance.deposit_repo import Check
from vera_shared.finance.repo import Operation, SyncResult
from vera_shared.inbox import finance_intake
from vera_shared.inbox import repo as inbox_repo
from vera_shared.inbox.contracts import InboxCandidate
from vera_shared.inbox.finance_source import FinanceSource
from vera_shared.pult_bridge import VIA_MCP

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"

SCOPE = "a" * 64
CARD = "/v5/card/transaction/query-asset-records"
MONO_NAME = "mono · Мои · 1234 · abcdef"


def _sql(name: str) -> str:
    text = (MIGRATIONS / name).read_text(encoding="utf8")
    return "\n".join(line for line in text.splitlines() if not line.startswith("\\"))


def _test_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    return url


def _statement(at: int, day: str, amount: str, balance: str) -> dict:
    return {"at": at, "day": day, "amount": amount, "balance": balance, "hold": False, "transfer": False}


async def _seed() -> None:
    await st.put("finance_mono", "self", {
        "person": "p", "encrypted": "enc:secret", "last": 1764547200, "since": 0,
        "accounts": {"k1": {"account": MONO_NAME, "currency": "UAH", "active": True, "credit": 0}}})
    await st.put("finance_mono_month", "k1:2026-12", {"items": {
        "s1": _statement(1764547200, "2026-12-01", "-10.00", "90.00"),
        "s2": _statement(1764633600, "2026-12-02", "25.50", "115.50")}})
    await st.put("finance_balances", "UAH", {"rev": 3, "excluded": [], "snapshots": [
        {"account": MONO_NAME, "day": "2026-12-01", "balance": "90.00", "mono": "k1", "ts": 1,
         "observed_at": "2026-12-01T10:00:00+07:00", "estimated": False},
        {"account": "Наличные", "day": "2026-12-01", "balance": "40"},
        {"account": "Наличные", "day": "2026-12-02", "balance": None}]})
    await st.put("finance_balances", "USD", {"rev": 1, "snapshots": [
        {"account": "Bybit", "day": "2026-12-02", "balance": "500.5", "provider": "bybit"}]})
    await st.put("finance_bybit", SCOPE, {"configured": True, "last_sync": "2026-12-02T04:00:00+00:00",
                                          "errors": ["purchases"], "refusals": {CARD: 120110001}})
    await st.put("finance_bybit", SCOPE + "/2026-12", {"at": "x", "items": {"bybit-202612p1": {
        "id": "bybit-202612p1", "proof": "p1", "kind": "expense", "amount": "12.3", "currency": "usd",
        "day": "2026-12-02", "preview": "Bybit Card · 02.12.2026 10:30", "title": "Покупка по карте · Bybit"}}})
    await st.put("finance", "r1", {"rev": 2, "kind": "expense", "day": "2026-12-01", "amount": "7",
                                   "currency": "USD", "title": "Кофе", "account": "Наличные", "payer": "self",
                                   "payments": {}, "archived": False})


async def _parity_ok() -> None:
    rows = await repo.parity()
    assert rows and all(r["kv"] == r["tables"] for r in rows), rows


async def _migrated(pg_schema_reset) -> asyncpg.Connection:
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    async with engine.begin() as db:
        await pg_schema_reset(db)
    await conn.execute("DROP VIEW IF EXISTS fin_postings")
    await conn.execute("DROP TABLE IF EXISTS fin_tx_links, fin_transactions, fin_balances, fin_records,"
                       " fin_sync_state, fin_accounts")
    await _seed()
    for _ in range(2):
        await conn.execute(_sql("094_finance_tables.sql"))
        await conn.execute(_sql("095_finance_mirror.sql"))
    await _parity_ok()
    return conn


@pytest.mark.asyncio
async def test_f4_finance_route_recovers_and_admits_once_under_concurrent_ticks(pg_schema_reset):
    conn = await _migrated(pg_schema_reset)
    try:
        statement_rows = await conn.fetch("UPDATE fin_transactions SET at=now() WHERE op_type='statement' RETURNING id")
        legacy, fresh = sorted(r["id"] for r in statement_rows)
        inbox_id = await inbox_repo.admit(InboxCandidate(
            source_kind="transaction", source_ref=str(legacy), cursor=legacy, tx_id=legacy))

        async def confirmed_refs():
            return {"mono:k1"}

        source = FinanceSource(confirmed_refs)
        await asyncio.gather(finance_intake.run_once(source), finance_intake.run_once(source))
        receipts = await conn.fetch(
            "SELECT id, tx_id, reaction, status, decided_by, summary, task_id, jsonb_array_length(steps) "
            "FROM inbox_items WHERE source_kind='transaction' ORDER BY tx_id")
        assert [r["tx_id"] for r in receipts] == [legacy, fresh]
        assert receipts[0]["id"] == inbox_id
        assert [tuple(r)[2:] for r in receipts] == [("to_finance", "decided", "rule:transaction", None, None, 1)] * 2
        assert await conn.fetchval("SELECT count(*) FROM inbox_attempts") == 0
        assert await finance_intake.run_once(source) == 0
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_migration_mirror_parity_and_repo(pg_schema_reset):
    conn = await _migrated(pg_schema_reset)
    try:

        mono = await conn.fetchrow("SELECT * FROM fin_accounts WHERE provider_ref='mono:k1'")
        assert (mono["owner"], mono["currency"], mono["source"]) == ("self", "UAH", "mono")
        tx = await conn.fetch("SELECT account_id, amount, currency, op_type FROM fin_transactions "
                              "WHERE kv_ref='finance_mono_month/k1:2026-12' ORDER BY at")
        assert [(r["account_id"], r["amount"], r["currency"]) for r in tx] == [
            (mono["id"], Decimal("-10.00"), "UAH"), (mono["id"], Decimal("25.50"), "UAH")]
        assert await conn.fetchval("SELECT account_id FROM fin_balances WHERE source='mono'") == mono["id"]
        card = await conn.fetchrow("SELECT * FROM fin_transactions WHERE external_hash='bybit-card:p1'")
        assert card["amount"] == Decimal("-12.3") and card["currency"] == "USD"
        assert card["at"] == datetime(2026, 12, 2, 3, 30, tzinfo=UTC)
        bybit_id = await repo.bybit_account(SCOPE)
        assert card["account_id"] == bybit_id
        assert await conn.fetchval("SELECT account_id FROM fin_balances WHERE source='bybit'") == bybit_id
        state = await conn.fetchrow("SELECT ret_code, last_ok_at FROM fin_sync_state WHERE endpoint='card'")
        assert state["ret_code"] == 120110001 and state["last_ok_at"] is None
        assert "encrypted" not in await conn.fetchval(
            "SELECT kv::text FROM fin_sync_state WHERE source='mono'")
        assert await conn.fetchval("SELECT amount FROM fin_balances WHERE day='2026-12-02' AND source='manual'") is None

        await _live_mirror(conn, tx_id=await conn.fetchval("SELECT id FROM fin_transactions WHERE external_hash='mono:s1'"))
        await _repository(bybit_id)
    finally:
        await conn.close()
        await close_engine()


async def _live_mirror(conn: asyncpg.Connection, tx_id: int) -> None:
    month = await st.find("finance_mono_month", "k1:2026-12")
    month["items"]["s3"] = _statement(1764720000, "2026-12-03", "-1.00", "114.50")
    await st.put("finance_mono_month", "k1:2026-12", month)
    assert await conn.fetchval("SELECT id FROM fin_transactions WHERE external_hash='mono:s1'") == tx_id
    assert await conn.fetchval("SELECT count(*) FROM fin_transactions WHERE kv_ref LIKE 'finance\\_mono%'") == 3
    await conn.execute("DELETE FROM console_studio_items WHERE kind='finance' AND id='r1'")
    assert await conn.fetchval("SELECT count(*) FROM fin_records") == 0
    # Документ чужой формы не откатывает запись KV.
    await conn.execute("INSERT INTO console_studio_items(kind, id, body) VALUES ('finance_balances', 'EUR', '[1]')")
    await _parity_ok()
    await conn.execute("DELETE FROM fin_transactions WHERE external_hash='mono:s3'")
    assert any(r["kv"] != r["tables"] for r in await repo.parity())
    assert await conn.fetchval("SELECT finance_resync()") > 0
    await _parity_ok()


async def _repository(account: int) -> None:
    op = Operation(external_hash="bybit-deposit:d1", op_type="deposit", at=datetime(2026, 12, 3, tzinfo=UTC),
                   day=date(2026, 12, 3), amount=Decimal(5), currency="USDT", raw={"coin": "USDT"})
    assert await repo.upsert_operations(account, [op, op]) == 2
    assert await repo.upsert_operations(account, []) == 0
    await repo.record_sync("bybit", SCOPE, "deposit", SyncResult(ok=True, imported=1, cursor_ms=10))
    await repo.record_sync("bybit", SCOPE, "deposit", SyncResult(ok=False, ret_code=10005, ret_msg="denied",
                                                                 missing_permission="Assets: Read"))
    assert (await repo.sync_position("bybit", SCOPE, "deposit")).cursor_ms == 10
    report = {r["endpoint"]: r for r in await repo.sync_report("bybit")}
    deposit = report["deposit"]
    assert (deposit["imported"], deposit["ret_code"], deposit["missing_permission"]) == (1, 10005, "Assets: Read")
    assert deposit["last_ok_at"] is not None
    await _parity_ok()


T0 = 1764657000000  # одна отметка времени на все события дня (мс)


def _journals_of_one_day() -> list[Operation]:
    """Одна покупка картой p1 (-12.3), одна сделка, перевод и конвертация — так, как их повторяют журналы Bybit."""
    trade = {"execId": "e1", "execTime": T0, "side": "Buy", "execQty": "0.001", "symbol": "BTCUSDT"}
    convert = {"exchangeTxId": "c1", "fromCoin": "USDT", "toCoin": "USDC", "fromAmount": "10", "toAmount": "10"}
    return [
        bybit_ops.execution("spot")(trade),
        bybit_ops.transaction_log({"id": "l1", "transactionTime": T0, "change": "-12.3", "currency": "USDT",
                                   "type": "CARD", "cashBalance": "87.7"}),
        bybit_ops.transaction_log({"id": "l2", "transactionTime": T0, "change": "0.001", "currency": "BTC",
                                   "type": "TRADE", "tradeId": "e1"}),
        bybit_ops.transaction_log({"id": "l3", "transactionTime": T0, "change": "-100", "currency": "USDT",
                                   "type": "TRANSFER_OUT"}),
        bybit_ops.transfer({"transferId": "t1", "timestamp": T0, "coin": "USDT", "amount": "100",
                            "fromAccountType": "UNIFIED", "toAccountType": "FUND"}),
        # Конвертация приходит и из истории конвертаций, и из заказов обмена — под одним exchangeTxId.
        bybit_ops.convert({**convert, "createdAt": T0}),
        bybit_ops.convert({**convert, "createdTime": T0 // 1000}),
    ]


def _withdrawal(status: str) -> Operation:
    return bybit_ops.withdrawal({"withdrawId": "w1", "coin": "USDT", "amount": "20", "createTime": T0,
                                 "status": status})


@pytest.mark.asyncio
async def test_journals_and_status_updates_do_not_double_postings(pg_schema_reset):
    conn = await _migrated(pg_schema_reset)
    try:
        account = await repo.bybit_account(SCOPE)
        deposit = bybit_ops.deposit({"id": "d1", "coin": "USDT", "amount": "50", "successAt": T0, "status": 3})
        for status in ("Pending", "BlockchainConfirmed", "success", "success"):
            await repo.upsert_operations(account, [*_journals_of_one_day(), deposit, _withdrawal(status)])
        tx_id = await conn.fetchval("SELECT id FROM fin_transactions WHERE external_hash='bybit-withdrawal:w1'")
        # Статус покупки по карте в KV меняется — строка та же.
        for title in ("Покупка по карте · Bybit · ожидает", "Покупка по карте · Bybit"):
            doc = await st.find("finance_bybit", SCOPE + "/2026-12")
            doc["items"]["bybit-202612p1"]["title"] = title
            await st.put("finance_bybit", SCOPE + "/2026-12", doc)

        by_type = dict(await conn.fetch("SELECT op_type, count(*) FROM fin_transactions WHERE account_id=$1"
                                        " GROUP BY 1", account))
        assert by_type == {"card": 1, "execution": 1, "transaction_log": 3, "transfer": 1, "convert": 1,
                           "deposit": 1, "withdrawal": 1}
        postings = await conn.fetch("SELECT external_hash, amount FROM fin_postings WHERE account_id=$1"
                                    " ORDER BY external_hash", account)
        assert [(r["external_hash"], r["amount"]) for r in postings] == [
            ("bybit-card:p1", Decimal("-12.3")), ("bybit-deposit:d1", Decimal(50)),
            ("bybit-withdrawal:w1", Decimal(-20))]
        assert await conn.fetchval("SELECT sum(amount) FROM fin_postings WHERE account_id=$1", account) \
            == Decimal("17.7")
        withdrawal = await conn.fetchrow("SELECT id, raw->>'status' AS status FROM fin_transactions"
                                         " WHERE external_hash='bybit-withdrawal:w1'")
        assert (withdrawal["id"], withdrawal["status"]) == (tx_id, "success")
        assert await conn.fetchval("SELECT description FROM fin_transactions"
                                   " WHERE external_hash='bybit-card:p1'") == "Покупка по карте · Bybit"
        # Журналы живут только в таблицах (kv_ref NULL): сверка с KV и ручные записи не меняются.
        assert await conn.fetchval("SELECT count(*) FROM fin_transactions WHERE kv_ref IS NULL") == 8
        assert await conn.fetchval("SELECT count(*) FROM fin_records") == 1
        await _parity_ok()
    finally:
        await conn.close()
        await close_engine()


async def _account_of(conn: asyncpg.Connection, tx_hash: str) -> str:
    return await conn.fetchval("SELECT a.external_hash FROM fin_transactions t JOIN fin_accounts a"
                               " ON a.id = t.account_id WHERE t.external_hash=$1", tx_hash)


@pytest.mark.asyncio
async def test_bybit_shop_is_added_to_the_same_card_row(pg_schema_reset):
    """Повторное чтение: магазин в той же строке, решённая владельцем строка не меняется, сверка сходится."""
    conn = await _migrated(pg_schema_reset)
    try:
        key = SCOPE + "/2026-12"
        doc = await st.find("finance_bybit", key)
        card = doc["items"]["bybit-202612p1"]
        doc["items"]["bybit-202612p2"] = {**card, "id": "bybit-202612p2", "proof": "p2"}
        await st.put("finance_bybit", key, doc)
        await conn.execute("UPDATE fin_transactions SET status='explained', explained_by='owner', explanation='Еда'"
                           " WHERE external_hash='bybit-card:p2'")
        fields = ("SELECT id, external_hash, amount, currency, day, at, status, explanation FROM fin_transactions"
                  " WHERE op_type='card' ORDER BY external_hash")
        before = await conn.fetch(fields)
        async with st.atomic(), st._use() as s:
            assert await repo.owner_answered(s, ["bybit-card:p1", "bybit-card:p2"]) == {"bybit-card:p2"}
            doc["items"]["bybit-202612p1"] = {**card, "title": "Покупка по карте · Shop One", "merchant": {"name": "Shop One"}}
            await st.put("finance_bybit", key, doc)
            assert await repo.fill_counterparty(s, {"bybit-card:p1": "Shop One"}) == 1
            assert await repo.fill_counterparty(s, {"bybit-card:p1": "Shop Two"}) == 0
        assert await conn.fetch(fields) == before and len(before) == 2
        names = await conn.fetch("SELECT description, counterparty_raw FROM fin_transactions WHERE op_type='card'"
                                 " ORDER BY external_hash")
        assert [tuple(r) for r in names] == [("Покупка по карте · Shop One", "Shop One"), (card["title"], None)]
        await _parity_ok()
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_same_name_accounts_and_bybit_scope_change_stay_apart(pg_schema_reset):
    conn = await _migrated(pg_schema_reset)
    try:
        # Вторая карта Mono с тем же именем и валютой.
        mono = await st.find("finance_mono", "self")
        mono["accounts"]["k2"] = {"account": MONO_NAME, "currency": "UAH", "active": True, "credit": 0}
        await st.put("finance_mono", "self", mono)
        await st.put("finance_mono_month", "k2:2026-12", {"items": {
            "s9": _statement(1764547300, "2026-12-01", "-3.00", "7.00")}})
        balances = await st.find("finance_balances", "UAH")
        balances["snapshots"].append({"account": MONO_NAME, "day": "2026-12-01", "balance": "7.00", "mono": "k2"})
        await st.put("finance_balances", "UAH", balances)

        assert await _account_of(conn, "mono:s1") == "mono:k1"
        assert await _account_of(conn, "mono:s9") == "mono:k2"
        same_name = await conn.fetch("SELECT external_hash FROM fin_accounts WHERE name=$1 ORDER BY 1", MONO_NAME)
        assert [r["external_hash"] for r in same_name] == ["mono:k1", "mono:k2"]
        day_points = await conn.fetch("SELECT a.external_hash, b.amount FROM fin_balances b JOIN fin_accounts a"
                                      " ON a.id = b.account_id WHERE b.day='2026-12-01' AND a.name=$1 ORDER BY 1",
                                      MONO_NAME)
        assert [(r["external_hash"], r["amount"]) for r in day_points] == [
            ("mono:k1", Decimal("90.00")), ("mono:k2", Decimal("7.00"))]

        # Смена профиля Bybit: новый ключ, своя покупка картой и свой журнал.
        old_account = await repo.bybit_account(SCOPE)
        new_scope = "b" * 64
        await st.put("finance_bybit", new_scope, {"configured": True, "last_sync": "2026-12-03T04:00:00+00:00"})
        await st.put("finance_bybit", new_scope + "/2026-12", {"items": {"bybit-202612p2": {
            "id": "bybit-202612p2", "proof": "p2", "kind": "expense", "amount": "4", "currency": "usd",
            "day": "2026-12-03", "title": "Покупка по карте · Bybit"}}})
        new_account = await repo.bybit_account(new_scope)
        assert new_account != old_account
        await repo.upsert_operations(old_account, [_withdrawal("success")])
        await conn.fetchval("SELECT finance_resync()")

        assert await _account_of(conn, "bybit-card:p1") == "bybit:" + SCOPE
        assert await _account_of(conn, "bybit-card:p2") == "bybit:" + new_scope
        assert await _account_of(conn, "bybit-withdrawal:w1") == "bybit:" + SCOPE
        assert await conn.fetchval("SELECT account_id FROM fin_balances WHERE source='bybit'") == new_account
        await _parity_ok()
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_parity_compares_keys_values_and_links(pg_schema_reset):
    conn = await _migrated(pg_schema_reset)
    try:
        # Суммы и числа те же, но остатки двух счетов поменяны местами, операция на чужом счёте, запись правлена.
        await conn.execute(
            "UPDATE fin_balances b SET amount = CASE b.amount WHEN 90 THEN 40 ELSE 90 END"
            " WHERE b.day='2026-12-01' AND b.kv_ref='UAH' AND b.amount IN (40, 90)")
        await conn.execute("UPDATE fin_transactions SET account_id=$1 WHERE external_hash='mono:s1'",
                           await repo.bybit_account(SCOPE))
        await conn.execute("UPDATE fin_records SET kv = kv || '{\"amount\": \"8\"}' WHERE id='r1'")
        await conn.execute("UPDATE fin_transactions SET description='другое' WHERE external_hash='bybit-card:p1'")

        checks = {r["check"]: (r["kv"], r["tables"]) for r in await repo.parity()}
        assert checks["balances"][0] == checks["balances"][1]
        assert checks["balances_days_differ"] == (0, 0)
        assert checks["mono_operations"][0] == checks["mono_operations"][1]
        assert {name: checks[name] for name in checks if name.endswith("_rows_differ")} == {
            "balances_rows_differ": (0, 4), "mono_rows_differ": (0, 2),
            "bybit_card_rows_differ": (0, 2), "records_rows_differ": (0, 2)}

        await conn.fetchval("SELECT finance_resync()")
        await _parity_ok()
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_pg_read_shapes_equal_kv(pg_schema_reset):
    conn = await _migrated(pg_schema_reset)
    try:
        # Ручные записи: документ целиком, порядок как у KV.
        await st.put("finance", "r2", {"rev": 1, "kind": "income", "day": "2026-12-02", "amount": "5",
                                       "currency": "USD", "title": "Доход", "at": "2026-12-02T01:00:00+00:00"})
        assert await repo.records_if_fresh() == await st.rows("finance")
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_pg_fallback_reads_kv_while_mirror_lags(pg_schema_reset, monkeypatch):
    from dashboard.console.studio_team import finance_read as fr

    conn = await _migrated(pg_schema_reset)
    monkeypatch.setenv("FINANCE_READ", "pg_fallback")
    monkeypatch.setattr(fr.stats, "_totals", {})
    try:
        assert await fr.rows("finance") == await repo.records_if_fresh()  # свежее зеркало читается из таблиц
        await conn.execute("ALTER TABLE console_studio_items DISABLE TRIGGER USER")
        new = {"rev": 1, "kind": "income", "day": "2026-12-03", "amount": "9", "currency": "USD", "title": "Новая"}
        await st.put("finance", "r9", new)  # добавили, зеркало отстало
        assert await repo.records_if_fresh() is None
        records = {r["id"]: r for r in await fr.rows("finance")}
        assert set(records) == {"r1", "r9"}
        assert records["r9"]["title"] == "Новая"
        await conn.execute("ALTER TABLE console_studio_items ENABLE TRIGGER USER")
        await conn.execute("SELECT finance_resync()")
        assert await repo.records_if_fresh() is not None
        await conn.execute("ALTER TABLE console_studio_items DISABLE TRIGGER USER")
        await st.put("finance", "r1", {**await st.find("finance", "r1"), "rev": 3, "title": "Правка"})  # правка
        assert await repo.records_if_fresh() is None
        assert {r["id"]: r["title"] for r in await fr.rows("finance")}["r1"] == "Правка"
        await conn.execute("ALTER TABLE console_studio_items ENABLE TRIGGER USER")
        await conn.execute("SELECT finance_resync()")
        await conn.execute("ALTER TABLE console_studio_items DISABLE TRIGGER USER")
        await conn.execute("DELETE FROM console_studio_items WHERE kind='finance' AND id='r9'")  # удаление
        assert await repo.records_if_fresh() is None
        assert {r["id"] for r in await fr.rows("finance")} == {"r1"}
        await fr.stats.drain()
        [counts] = await st.rows("finance_read_stats")
        assert (counts["table"], counts["stale"], counts["error"]) == (1, 3, 0)
    finally:
        await conn.execute("ALTER TABLE console_studio_items ENABLE TRIGGER USER")
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_fresh_read_is_one_snapshot_under_concurrent_edit(pg_schema_reset, monkeypatch):
    import asyncio

    conn = await _migrated(pg_schema_reset)
    other = await asyncpg.connect(_test_url().replace("postgresql+asyncpg:", "postgresql:"))
    try:
        before = await st.rows("finance")
        # Тот же оператор, но чтение таблицы затягивается: правка из другого соединения успевает закоммититься.
        slow = repo._FRESH_READ.replace("FROM fin_records r", "FROM fin_records r, (SELECT pg_sleep(1.5)) p")
        monkeypatch.setattr(repo, "_FRESH_READ", slow)
        reading = asyncio.create_task(repo.records_if_fresh())
        await asyncio.sleep(0.5)
        edited = {**before[0], "rev": before[0]["rev"] + 1, "title": "Правка во время чтения"}
        await other.execute(
            "UPDATE console_studio_items SET body = $1::jsonb WHERE kind = 'finance' AND id = $2",
            json.dumps(edited), edited["id"])
        result = await reading
        assert result is None or result == before  # согласованное состояние: старое целиком или KV
        monkeypatch.undo()
        assert await repo.records_if_fresh() == await st.rows("finance")
    finally:
        await other.close()
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_read_counter_does_not_wait_for_locks_or_touch_the_caller(pg_schema_reset, monkeypatch):
    from dashboard.console.studio_team import finance_read as fr
    from dashboard.console.studio_team import repo as studio

    async def total() -> int:
        await fr.stats.drain()
        return sum(d["table"] for d in await st.rows(fr.stats.STORE))

    conn = await _migrated(pg_schema_reset)
    monkeypatch.setenv("FINANCE_READ", "pg_fallback")
    monkeypatch.setattr(fr.stats, "_totals", {})
    try:
        expected = await st.rows("finance")
        await asyncio.gather(*(fr.rows("finance") for _ in range(8)))
        assert await total() == 8  # одновременные чтения не теряют друг друга
        held = conn.transaction()
        await held.start()
        await conn.execute("SELECT pg_advisory_xact_lock($1)", studio.LOCK_KEY)
        assert await asyncio.wait_for(fr.rows("finance"), 1) == expected
        assert await total() == 9  # общая блокировка Студии счётчику не нужна
        monkeypatch.setattr(fr.stats, "TIMEOUT_S", 0.3)
        await conn.execute("SELECT 1 FROM console_studio_items WHERE kind = 'finance_read_stats' FOR UPDATE")
        assert await asyncio.wait_for(fr.rows("finance"), 1) == expected
        assert await total() == 9  # строка занята: страница верна, счёт подождёт
        await held.rollback()
        assert await total() == 10  # после освобождения дописан весь итог
        [doc] = await st.rows(fr.stats.STORE)
        assert doc["reads"] == 10 and doc["failed_writes"] >= 1
        held = conn.transaction()
        await held.start()
        await conn.execute("SELECT 1 FROM console_studio_items WHERE kind = 'finance_read_stats' FOR UPDATE")
        async with st.atomic():
            await st.put("note", "n1", {"text": "x"})
            assert await fr.rows("finance") == expected
            await fr.stats.drain()
            await st.put("note", "n2", {"text": "y"})
        await held.rollback()
        assert {d["id"] for d in await st.rows("note")} == {"n1", "n2"}
        assert await total() == 11
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_deposit_checks_keep_the_row_its_explanation_and_the_transition(pg_schema_reset):
    conn = await _migrated(pg_schema_reset)
    try:
        def charged(number: str, amount: str) -> Check:
            at = datetime(2026, 12, 2, 5, tzinfo=UTC)
            return Check(number, "charged", at, at.date(), Decimal(amount), Decimal(amount))

        async def save(account: int, *checks: Check) -> int:
            return await deposit_repo.save_checks(account, checks, currency="VND", source="poster:dash.getTransactions")

        mine = await deposit_repo.account("poster:mine", "Депозит Veranda", "VND")
        other = await deposit_repo.account("poster:other", "Депозит Veranda", "VND")
        assert mine != other and mine == await deposit_repo.account("poster:mine", "Депозит Veranda", "VND")
        assert [await save(mine, charged("1", "100"), charged("2", "200")) for _ in range(2)] == [2, 0]
        await save(other, charged("1", "300"))  # тот же номер чека в другом аккаунте
        tx = await conn.fetchval("UPDATE fin_transactions SET status='explained', explanation='Обед', explained_by='owner'"
                                 " WHERE account_id=$1 AND amount=-100 RETURNING id", mine)
        await conn.execute("INSERT INTO fin_tx_links (tx_id, event_id, kind) VALUES ($1, 77, 'receipt')", tx)

        assert await save(mine, Check("1", "removed"), Check("9", "removed")) == 1
        row = await conn.fetchrow("SELECT * FROM fin_transactions WHERE id=$1", tx)
        raw = json.loads(row["raw"])
        assert (row["amount"], row["explanation"], row["explained_by"]) == (Decimal(-100), "Обед", "owner")
        assert raw["state"] == "removed" and raw["changes"][0]["old"]["state"] == "charged"
        assert await conn.fetchval("SELECT count(*) FROM fin_tx_links WHERE tx_id=$1", tx) == 1
        await save(mine, charged("1", "150"))
        row = await conn.fetchrow("SELECT amount, raw, explanation FROM fin_transactions WHERE id=$1", tx)
        assert (row["amount"], row["explanation"], len(json.loads(row["raw"])["changes"])) == (Decimal(-150), "Обед", 2)

        assert await conn.fetchval("SELECT count(*) FROM fin_postings WHERE op_type='deposit_charge'") == 0
        assert [(r["amount"], r["state"], r["check_sum"]) for r in await deposit_repo.entries("poster:other")] == [
            (Decimal(-300), "charged", "300")]
        assert len(await deposit_repo.entries("poster:mine")) == 2

        cafe = await deposit_repo.account("poster:mine:cafe", "Veranda", "VND", "cafe")
        await save(cafe, replace(charged("1", "70"), op=deposit_repo.ORDER, method="card"),
                   replace(charged("1", "900"), op=deposit_repo.DIVIDEND, method="cash", proof="payee", category="80"))
        assert {(r["op"], r["amount"], r["method"]) for r in await deposit_repo.entries("poster:mine")} >= {
            ("cafe_order", Decimal(-70), "card"), ("dividend", Decimal(900), "cash")}
        assert await deposit_repo.active("poster:mine:cafe", "dividend") == {
            "1": {"number": "1", "day": charged("1", "1").day, "proof": "payee", "category": "80", "comment": None,
                  "method": "cash", "state": "charged"}}
        await save(cafe, Check("1", deposit_repo.MISSING, op=deposit_repo.DIVIDEND, proof="payee", category="80"))
        assert (await deposit_repo.active("poster:mine:cafe", "dividend"))["1"]["state"] == "missing"
        [row] = [r for r in await deposit_repo.entries("poster:mine") if r["op"] == "dividend"]
        assert (row["number"], row["proof"], row["category"], row["comment"], row["state"]) == ("1", "payee", "80", None, "missing")
        assert row["at"].tzinfo is not None
        assert await conn.fetchval("SELECT count(*) FROM fin_postings WHERE account_id=$1", cafe) == 0
        await repo.record_sync("poster", "mine", "clients.getClient", SyncResult(ok=False, ret_code=10))
        [state] = await repo.scope_report("poster", "mine")
        assert state["last_ok_at"] is None and state["ret_code"] == 10
        assert await repo.scope_report("poster", "other") == []
        await _parity_ok()
    finally:
        await conn.close()
        await close_engine()


@pytest.mark.asyncio
async def test_poster_reading_and_a_decision_wait_for_each_other(pg_schema_reset, monkeypatch):
    conn = await _migrated(pg_schema_reset)
    agent = VIA_MCP.set(True)
    try:
        at = datetime(2026, 12, 2, 5, tzinfo=UTC)
        account = await deposit_repo.account("poster:mine", "Депозит Veranda", "VND")

        async def read(state: str) -> int:
            check = Check("1", state, at, at.date(), Decimal(100), op=deposit_repo.TOPUP) if state == "charged" else Check(
                "1", state, op=deposit_repo.TOPUP)
            return await deposit_repo.save_checks(account, [check], currency="VND", source="poster:test")

        await read("charged")
        [row] = await deposit_repo.entries("poster:mine")

        async def change() -> poster_review.Decision:
            doc = await poster_review.load("mine")
            return poster_review.Decision(id=f"deposit:{row['id']}", seen=poster_review.token(row, doc), mine=True)

        held = conn.transaction()  # чтение Poster уже изменило строку, но ещё не завершилось
        await held.start()
        await conn.execute("UPDATE fin_transactions SET raw = jsonb_set(raw, '{state}', '\"missing\"') WHERE id = $1", row["id"])
        late = asyncio.create_task(poster_review.decide("mine", await change()))
        await asyncio.sleep(0.3)
        assert not late.done()
        await held.commit()
        with pytest.raises(HTTPException) as refused:
            await late
        assert refused.value.status_code == 409 and "decisions" not in await poster_review.load("mine")

        await read("charged")
        save, reading = poster_review._save, []

        async def slow(scope, doc, **fields):
            reading.append(asyncio.create_task(read("missing")))
            await asyncio.sleep(0.3)
            assert not reading[0].done()  # строка занята решением
            await save(scope, doc, **fields)

        monkeypatch.setattr(poster_review, "_save", slow)
        await poster_review.decide("mine", await change())
        assert await reading[0] == 1
        [after] = await deposit_repo.entries("poster:mine")
        assert after["state"] == "missing" and (await poster_review.load("mine"))["decisions"]["deposit_topup:1"]["mine"]
    finally:
        VIA_MCP.reset(agent)
        await conn.close()
        await close_engine()
