"""Bybit history → fin_transactions: synthetic rows, fake repository, no network."""
import asyncio
import tracemalloc
from contextlib import nullcontext
from decimal import Decimal

import pytest
from dashboard.console.finance import (
    bybit,
    bybit_guard,
    bybit_ledger,
    bybit_ops,
    bybit_worker,
    service,
)
from vera_shared.finance.repo import SyncResult

pytestmark = pytest.mark.asyncio
NOW = 100 * bybit_ledger.DAY


class FakeRepo:
    def __init__(self, cursors=None):
        self.cursors = dict(cursors or {})
        self.ops = {}
        self.records = []

    async def bybit_account(self, scope):
        return 7

    async def upsert_operations(self, account, ops):
        assert account == 7
        self.ops.update({op.external_hash: op for op in ops})
        return len(ops)

    async def sync_cursor(self, source, scope, endpoint):
        return self.cursors.get(endpoint)

    async def record_sync(self, source, scope, endpoint, result):
        if result.cursor_ms is not None:
            self.cursors[endpoint] = result.cursor_ms
        self.records.append((endpoint, result))


class FakeReader:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def query(self, path, **params):
        self.calls.append((path, params))
        return self.handler(path, params)


@pytest.fixture
def fake(monkeypatch):
    repo = FakeRepo()
    monkeypatch.setattr(bybit_ledger, "repo", repo)
    monkeypatch.setattr(bybit_ledger, "PAUSE", 0)
    monkeypatch.setattr(bybit_guard, "hold", lambda scope, wait_s=0: nullcontext())
    monkeypatch.setattr(bybit_ledger.time, "time", lambda: NOW / 1000)
    return repo


def spec(key):
    return next(s for s in bybit_ledger.ENDPOINTS if s.key == key)


def test_parsers_sign_amounts_and_drop_addresses():
    dep = bybit_ops.deposit({"id": "d1", "coin": "usdt", "amount": "5", "successAt": "1700000000000",
                             "toAddress": "addr", "tag": "t", "chain": "TRX", "status": 3})
    assert dep.amount == Decimal(5) and dep.currency == "USDT" and dep.op_type == "deposit"
    assert "toAddress" not in dep.raw and "tag" not in dep.raw and dep.external_hash == "bybit-deposit:d1"
    out = bybit_ops.withdrawal({"withdrawId": "w", "coin": "BTC", "amount": "0.1", "createTime": "1700000000000",
                                "address": "addr", "status": "success"})
    assert out.amount == Decimal("-0.1") and "address" not in out.raw
    log = bybit_ops.transaction_log({"id": "x", "transactionTime": "1700000000000", "change": "-1.5",
                                     "currency": "USDT", "cashBalance": "10", "type": "TRADE"})
    assert log.balance_after == Decimal(10) and log.description == "TRADE"
    sell = bybit_ops.execution("spot")({"execId": "e", "execTime": "1700000000000", "side": "Sell",
                                        "execQty": "2", "symbol": "BTCUSDT"})
    assert sell.amount == Decimal(-2) and sell.raw["category"] == "spot"
    old = bybit_ops.convert({"exchangeTxId": "c", "createdTime": "1700000000", "fromCoin": "USDT",
                             "toCoin": "BTC", "fromAmount": "3", "toAmount": "0.001"})
    new = bybit_ops.convert({"exchangeTxId": "c", "createdAt": "1700000000000", "fromCoin": "USDT",
                             "toCoin": "BTC", "fromAmount": "3", "toAmount": "0.001"})
    assert old.at == new.at and old.external_hash == new.external_hash and old.amount == Decimal(-3)
    move = bybit_ops.transfer({"transferId": "t", "timestamp": "1700000000000", "coin": "USDT", "amount": "1",
                               "fromAccountType": "FUND", "toAccountType": "UNIFIED"})
    assert move.description == "FUND → UNIFIED"
    with pytest.raises(ValueError):
        bybit_ops.deposit({"id": "", "coin": "X", "amount": "1", "successAt": "1"})
    with pytest.raises(ValueError):
        bybit_ops.transaction_log({"id": "x", "transactionTime": "1", "change": "NaN", "currency": "X"})


async def test_windows_advance_with_cursor_paging(fake):
    def handler(path, params):
        if params.get("cursor"):
            return {"list": [{"id": "b", "transactionTime": params["startTime"], "change": "1", "currency": "USDT"}]}
        return {"list": [{"id": f"a{params['startTime']}", "transactionTime": params["startTime"], "change": "1",
                          "currency": "USDT"}], "nextPageCursor": "next"}

    reader = FakeReader(handler)
    s = spec("transaction_log")
    fake.cursors["transaction_log"] = NOW - 10 * bybit_ledger.DAY
    result = await bybit_ledger._endpoint(reader, "scope", 7, s, NOW)
    assert result.ok and result.cursor_ms == NOW - bybit_ledger.OVERLAP
    windows = [(p["startTime"], p["endTime"]) for _, p in reader.calls if "cursor" not in p]
    assert len(windows) == 2 and windows[0][1] == windows[1][0] and windows[1][1] == NOW
    assert all(p["accountType"] == "UNIFIED" and p["limit"] == 50 for _, p in reader.calls)
    assert result.imported == 4 and len(fake.ops) == 3


async def test_backfill_starts_from_env(fake, monkeypatch):
    monkeypatch.setenv("FINANCE_BYBIT_BACKFILL_DAYS", "3")
    monkeypatch.setattr(bybit_ledger, "MAX_WINDOWS", 1)
    reader = FakeReader(lambda path, params: {"rows": []})
    result = await bybit_ledger._endpoint(reader, "scope", 7, spec("deposit"), NOW)
    assert reader.calls[0][1]["startTime"] == NOW - 3 * bybit_ledger.DAY
    assert result.cursor_ms == NOW - bybit_ledger.OVERLAP


async def test_index_paging_and_page_cap(fake, monkeypatch):
    rows = [{"exchangeTxId": f"x{i}", "createdAt": "1700000000000", "fromCoin": "A", "toCoin": "B",
             "fromAmount": "1", "toAmount": "1"} for i in range(100)]
    pages = {1: rows, 2: rows[:3]}
    reader = FakeReader(lambda path, params: {"list": pages[params["index"]]})
    result = await bybit_ledger._endpoint(reader, "scope", 7, spec("convert"), NOW)
    assert result.imported == 103 and [p["index"] for _, p in reader.calls] == [1, 2]
    monkeypatch.setattr(bybit_ledger, "MAX_PAGES", 1)
    endless = FakeReader(lambda path, params: {"orderBody": rows[:1], "nextPageCursor": "more"})
    failed = await bybit_ledger._guarded(endless, "scope", 7, spec("exchange"), NOW)
    assert not failed.ok and failed.ret_msg == "ValueError"


async def test_refusal_codes_and_missing_permission(fake, monkeypatch):
    def handler(path, params):
        if path == "/v5/execution/list":
            raise bybit.BybitError(path, 10005, "Permission denied")
        if path == "/v5/account/transaction-log":
            raise bybit.BybitError(path, 10001, "params error")
        return {"list": [], "rows": [], "orderBody": []}

    reader = FakeReader(handler)

    class Context:
        async def __aenter__(self):
            return reader

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(bybit_ledger.bybit, "account_scope", lambda: "scope")
    monkeypatch.setattr(bybit_ledger.bybit, "reader", Context)
    results = await bybit_ledger.sync()
    assert results["execution:spot"] == SyncResult(ok=False, ret_code=10005, ret_msg="Permission denied",
                                                   missing_permission="Orders / Trade: Read")
    assert results["transaction_log"].ret_code == 10001 and results["transaction_log"].missing_permission is None
    assert results["deposit"].ok and results["convert"].ok
    assert {key for key, _ in fake.records} >= {s.key for s in bybit_ledger.ENDPOINTS}
    monkeypatch.setattr(bybit_ledger.bybit, "account_scope", lambda: "")
    assert await bybit_ledger.sync() == {}


async def test_worker_loop_runs_ledger_and_service_flag(monkeypatch):
    calls = []

    async def tick():
        calls.append("tick")
        return 3600

    async def ledger_tick():
        calls.append("ledger")
        raise RuntimeError

    monkeypatch.setattr(bybit_worker, "tick", tick)
    monkeypatch.setattr(bybit_worker, "ledger_tick", ledger_tick)
    wake = asyncio.Event()
    task = asyncio.create_task(bybit_worker.loop(wake, ledger=True))
    await asyncio.sleep(0.05)
    wake.set()
    await asyncio.sleep(0.05)
    task.cancel()
    assert calls[:3] == ["tick", "ledger", "tick"]
    # В пульте история Bybit не читается: только прежняя синхронизация карты.
    calls.clear()
    task = asyncio.create_task(bybit_worker.loop(wake))
    await asyncio.sleep(0.05)
    wake.set()
    await asyncio.sleep(0.05)
    task.cancel()
    assert calls[:2] == ["tick", "tick"] and "ledger" not in calls
    monkeypatch.delenv("FINANCE_SYNC", raising=False)
    assert service.runs_in_console()
    monkeypatch.setenv("FINANCE_SYNC", "service")
    assert not service.runs_in_console()


async def test_service_runs_both_loops_with_heartbeat(monkeypatch, tmp_path):
    events = []

    async def engine(*args):
        events.append("init")

    async def closed():
        events.append("close")

    async def bybit_loop(wake, ledger):
        events.append(f"ledger={ledger}")
        await asyncio.sleep(0.01)
        raise RuntimeError("stop")

    async def mono_loop():
        await asyncio.sleep(1)

    monkeypatch.setattr(service, "HEARTBEAT", tmp_path / "alive")
    monkeypatch.setattr(service, "init_engine", engine)
    monkeypatch.setattr(service, "close_engine", closed)
    monkeypatch.setattr(service.bybit_worker, "loop", bybit_loop)
    monkeypatch.setattr(service.mono_sync, "loop", mono_loop)
    with pytest.raises(RuntimeError):
        await service.main()
    assert events == ["init", "ledger=True", "close"] and (tmp_path / "alive").exists()


async def test_console_history_loop_survives_failures(monkeypatch):
    calls = []

    async def ledger_tick():
        calls.append("ledger")
        raise TimeoutError

    monkeypatch.setattr(bybit_worker, "ledger_tick", ledger_tick)
    monkeypatch.setattr(bybit_worker, "LEDGER_DELAY", 0)
    monkeypatch.setattr(bybit_worker, "LEDGER_EVERY", 0)
    task = asyncio.create_task(bybit_worker.ledger_loop())
    await asyncio.sleep(0.05)
    assert not task.done() and len(calls) > 1
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_interrupted_pass_continues_from_the_saved_window(fake, monkeypatch):
    transfer = spec("transfer")
    starts = []

    class Slow:
        async def query(self, path, **params):
            starts.append(params["startTime"])
            if len(starts) == 3:
                await asyncio.sleep(10)
            return {"list": []}

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.2):
            await bybit_ledger._endpoint(Slow(), "s", 7, transfer, NOW)
    saved = fake.cursors["transfer"]
    await bybit_ledger._endpoint(Slow(), "s", 7, transfer, NOW)
    assert saved == starts[2] == starts[3]


async def test_history_stops_without_a_mark_when_the_key_is_busy(fake, monkeypatch, caplog):
    def busy(scope, wait_s=0):
        assert wait_s == 0  # история не ждёт карту
        raise bybit_guard.Busy

    class Context:
        async def __aenter__(self):
            return FakeReader(lambda path, params: pytest.fail("запрос без ключа"))

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(bybit_guard, "hold", busy)
    monkeypatch.setattr(bybit, "account_scope", lambda: "scope")
    monkeypatch.setattr(bybit, "reader", Context)
    monkeypatch.setattr(bybit_worker.bybit_setup, "active", nullcontext)
    await bybit_worker.ledger_tick()
    assert fake.records == [] and fake.cursors == {} and "the key is busy" in caplog.text


async def test_stuck_request_frees_the_key_and_is_reported(fake, monkeypatch):
    class Stuck:
        async def query(self, path, **params):
            await asyncio.sleep(10)

    monkeypatch.setattr(bybit_ledger, "REQUEST_BUDGET", 0.05)
    result = await bybit_ledger._guarded(Stuck(), "s", 7, spec("transfer"), NOW)
    assert not result.ok and result.ret_msg == "TimeoutError"


async def test_full_window_is_stored_page_by_page_in_bounded_memory(monkeypatch, fake):
    sizes = []

    async def store(account, ops):
        sizes.append(len(ops))
        return len(ops)

    def page(path, params):
        first = len(sizes) * 50
        rows = [{"id": f"id-{first + i:040d}", "transactionTime": str(NOW), "change": "0.12345678", "currency": "USDT",
                 **{name: f"{name}-{first + i:040d}" for name in (
                     "type", "category", "symbol", "side", "qty", "size", "fee", "funding", "cashFlow", "tradePrice",
                     "feeRate", "tradeId", "orderId")}} for i in range(50)]
        return {"list": rows, "nextPageCursor": "next" if len(sizes) < bybit_ledger.MAX_PAGES - 1 else ""}

    monkeypatch.setattr(fake, "upsert_operations", store)
    reader = type("Reader", (), {"query": staticmethod(lambda path, **params: _answer(page(path, params)))})
    tracemalloc.start()
    try:
        imported = await bybit_ledger._load(reader, "s", 7, spec("transaction_log"), {"startTime": 0, "endTime": 1})
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert imported == 2000 and sizes == [50] * bybit_ledger.MAX_PAGES
    assert peak < 1_500_000, peak


async def _answer(value):
    return value
