"""Bybit history → fin_transactions: synthetic rows, fake repository, no network."""
import asyncio
import tracemalloc
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from dashboard.console.finance import (
    bybit,
    bybit_guard,
    bybit_ledger,
    bybit_ops,
    bybit_pay,
    bybit_worker,
    service,
)
from vera_shared.finance import bybit_history
from vera_shared.finance.repo import SyncPosition, SyncResult

pytestmark = pytest.mark.asyncio
NOW = 100 * bybit_ledger.DAY


class FakeRepo:
    def __init__(self, cursors=None):
        self.cursors = dict(cursors or {})
        self.resumes = {}
        self.revs = {}
        self.gaps = {}
        self.ops = {}
        self.records = []

    async def bybit_account(self, scope):
        return 7

    async def upsert_operations(self, account, ops):
        assert account == 7
        self.ops.update({op.external_hash: op for op in ops})
        return len(ops)

    async def sync_position(self, source, scope, endpoint):
        return SyncPosition(self.cursors.get(endpoint), self.resumes.get(endpoint), self.revs.get(endpoint, 0),
                            self.gaps.get(endpoint))

    async def save_position(self, source, scope, endpoint, new):
        if self.revs.get(endpoint, 0) != new.rev:
            return None
        if new.cursor_ms is not None:
            self.cursors[endpoint] = new.cursor_ms
        self.resumes[endpoint], self.revs[endpoint] = new.resume, new.rev + 1
        self.gaps[endpoint] = new.gap
        return replace(new, rev=new.rev + 1)

    async def stored(self, hashes):
        return sum(h in self.ops for h in hashes)

    async def convert_coins(self, account):
        return sorted({op.raw[side] for op in self.ops.values() for side in ("fromCoin", "toCoin")})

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
    monkeypatch.setattr(bybit_ledger, "bybit_history", repo)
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


async def test_index_paging(fake):
    rows = [{"exchangeTxId": f"x{i}", "createdAt": "1700000000000", "fromCoin": "A", "toCoin": "B",
             "fromAmount": "1", "toAmount": "1"} for i in range(100)]
    pages = {1: rows, 2: rows[:3]}
    reader = FakeReader(lambda path, params: {"list": pages[params["index"]]})
    result = await bybit_ledger._endpoint(reader, "scope", 7, spec("convert"), NOW)
    assert result.imported == 103 and [p["index"] for _, p in reader.calls] == [1, 2]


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
        async with asyncio.timeout(10):              # отметка пишется в потоке: ждём её, а не 10 мс
            while not service.HEARTBEAT.exists():
                await asyncio.sleep(0.01)
        raise RuntimeError("stop")

    async def mono_loop():
        await asyncio.sleep(60)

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
    assert fake.records == [] and fake.cursors == {} and "position is busy" in caplog.text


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
        return {"list": rows, "nextPageCursor": f"next-{len(sizes)}" if len(sizes) < bybit_ledger.MAX_PAGES - 1 else ""}

    monkeypatch.setattr(fake, "upsert_operations", store)
    reader = type("Reader", (), {"query": staticmethod(lambda path, **params: _answer(page(path, params)))})
    position = SyncPosition(resume={"start": 0, "end": 1, "opened": NOW, "token": ""})
    tracemalloc.start()
    try:
        imported, _ = await bybit_ledger._pages(reader, "s", 7, spec("transaction_log"), position)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert imported == 2000 and sizes == [50] * bybit_ledger.MAX_PAGES
    assert peak < 1_500_000, peak


async def _answer(value):
    return value


class Pages:
    """Окно из `total` страниц: курсор — номер следующей. fail(page) вызывается до ответа."""

    def __init__(self, total, fail=lambda page, params: None):
        self.total, self.fail, self.seen, self.windows = total, fail, [], []

    async def query(self, path, **params):
        page = int(params.get("cursor") or 0)
        self.fail(page, params)
        self.seen.append(page)
        self.windows.append((params["startTime"], params["endTime"]))
        row = {"id": f"{params['startTime']}-{page}", "transactionTime": params["startTime"], "change": "1",
               "currency": "USDT"}
        return {"list": [row], "nextPageCursor": str(page + 1) if page + 1 < self.total else ""}


async def test_long_window_goes_on_from_the_next_page_in_the_next_pass(fake):
    log = spec("transaction_log")
    fake.cursors["transaction_log"] = start = NOW - bybit_ledger.DAY
    reader = Pages(bybit_ledger.MAX_PAGES * 2 + 5)
    first = await bybit_ledger._endpoint(reader, "s", 7, log, NOW)
    assert first.ok and first.imported == bybit_ledger.MAX_PAGES and fake.cursors["transaction_log"] == start
    later = NOW + 900_000
    await bybit_ledger._endpoint(reader, "s", 7, log, later)
    assert set(reader.windows) == {(start, NOW)}  # окно не сдвигается, пока не дочитано
    await bybit_ledger._endpoint(reader, "s", 7, log, later)
    assert reader.seen[:reader.total] == list(range(reader.total))  # ни одна страница не повторена
    assert len({key for key in fake.ops if f":{start}-" in key}) == reader.total
    assert reader.windows[reader.total] == (NOW - bybit_ledger.OVERLAP, later)  # поздние проводки не потеряны


async def test_history_resumes_after_an_error_and_after_a_restart(fake):
    log, broken = spec("transaction_log"), [True]
    fake.cursors["transaction_log"] = NOW - bybit_ledger.DAY

    def fail(page, params):
        if page == 3 and broken:
            broken.pop()
            raise bybit_ledger.httpx.ConnectError("down")

    before = Pages(6, fail)
    failed = await bybit_ledger._guarded(before, "s", 7, log, NOW)
    assert not failed.ok and failed.ret_msg == "ConnectError" and before.seen == [0, 1, 2]
    after = Pages(6)  # новый процесс: всё состояние — в базе
    result = await bybit_ledger._guarded(after, "s", 7, log, NOW)
    assert result.ok and after.seen == [3, 4, 5] and len(fake.ops) == 6
    assert fake.resumes["transaction_log"] is None and result.cursor_ms == NOW - bybit_ledger.OVERLAP


async def test_expired_page_cursor_reads_half_of_the_window_from_its_start(fake):
    log = spec("transaction_log")
    fake.cursors["transaction_log"] = start = NOW - 4 * bybit_ledger.DAY
    fake.resumes["transaction_log"] = {"start": start, "end": NOW, "opened": NOW, "token": "7"}

    def fail(page, params):
        if page == 7:
            raise bybit.BybitError("path", 10001, "invalid cursor")

    refused = await bybit_ledger._guarded(Pages(9, fail), "s", 7, log, NOW)
    assert refused.ret_code == 10001 and fake.cursors["transaction_log"] == start
    reader = Pages(2)
    assert (await bybit_ledger._guarded(reader, "s", 7, log, NOW)).ok
    middle = start + 2 * bybit_ledger.DAY
    assert reader.seen == [0, 1, 0, 1] and list(dict.fromkeys(reader.windows)) == [(start, middle), (middle, NOW)]


@pytest.mark.parametrize("code", [10005, 10006, 10016])
async def test_refusal_not_about_the_page_keeps_the_page(fake, code):
    saved = {"start": 1, "end": NOW, "opened": NOW, "token": "7"}
    fake.resumes["transaction_log"] = saved

    def fail(page, params):
        raise bybit.BybitError("path", code, "refused")

    assert not (await bybit_ledger._guarded(Pages(9, fail), "s", 7, spec("transaction_log"), NOW)).ok
    assert fake.resumes["transaction_log"] == saved


async def test_repeated_page_cursor_is_an_error_not_an_endless_read(fake):
    reader = FakeReader(lambda path, params: {"list": [], "orderBody": [{
        "exchangeTxId": "x", "createdTime": "1700000000", "fromCoin": "A", "toCoin": "B", "fromAmount": "1",
        "toAmount": "1"}], "nextPageCursor": "same"})
    result = await bybit_ledger._guarded(reader, "s", 7, spec("exchange"), NOW)
    assert not result.ok and "does not move" in result.ret_msg and len(reader.calls) == 2


class Orders:
    """Список обменов без дат: новые сверху, по одному на страницу. Общий список теряет курсор на странице `lost`."""

    def __init__(self, rows, lost):
        self.rows, self.lost, self.calls = rows, lost, []

    async def query(self, path, **params):
        coins = {name: params[name] for name in ("fromCoin", "toCoin") if name in params}
        page = int(params.get("cursor") or 0)
        self.calls.append((*coins.items(), page))
        if not coins and page == self.lost:
            raise bybit.BybitError(path, 10001, "invalid cursor")
        found = [row for row in self.rows if all(row[name] == coin for name, coin in coins.items())]
        return {"orderBody": found[page:page + 1], "nextPageCursor": str(page + 1) if page + 1 < len(found) else ""}


def order(ident, coin, to="USDT"):
    return {"exchangeTxId": ident, "createdTime": "1700000000", "fromCoin": coin, "toCoin": to, "fromAmount": "1",
            "toAmount": "1"}


async def test_lost_page_of_a_list_without_dates_is_never_complete_and_never_loops(fake, monkeypatch):
    monkeypatch.setattr(bybit_ledger, "MAX_PAGES", 3)
    exchange = spec("exchange")
    hidden = order("hidden", "SOL", "ADA")  # ни одна из этих монет больше нигде не встречается
    rows = [order("1", "BTC"), order("2", "ETH"), order("3", "BTC"), order("4", "XRP"), hidden, order("6", "BTC")]
    reader = Orders(rows, lost=3)
    first = await bybit_ledger._guarded(reader, "s", 7, exchange, NOW)
    assert first.ok and fake.resumes["exchange"]["token"] == "3"  # 3 страницы, продолжение в следующем проходе
    lost = await bybit_ledger._guarded(reader, "s", 7, exchange, NOW)
    assert not lost.ok and lost.ret_code == 10001 and fake.gaps["exchange"] and "exchange" not in fake.cursors
    for _ in range(4):
        result = await bybit_ledger._guarded(reader, "s", 7, exchange, NOW)
        assert not result.ok and result.ret_msg == bybit_ledger.UNCONFIRMED
    found = {key.split(":")[1] for key in fake.ops}
    assert found == {"1", "2", "3", "4", "6"}  # фильтры по монетам достали всё, кроме неизвестной пары
    assert "exchange" not in fake.cursors
    reader.calls.clear()
    await bybit_ledger._guarded(reader, "s", 7, exchange, NOW)
    assert reader.calls == [(0,)]  # дальше только первая страница: новостей нет
    rows.insert(0, order("7", "DOGE"))
    await bybit_ledger._guarded(reader, "s", 7, exchange, NOW)
    assert "bybit-convert:7" in fake.ops and (("fromCoin", "DOGE"), 0) in reader.calls


async def test_whole_list_read_in_one_go_closes_the_gap(fake):
    fake.gaps["exchange"] = {"code": 10001, "since": 1, "done": [], "failed": []}
    result = await bybit_ledger._guarded(Orders([order("1", "BTC"), order("2", "ETH")], None), "s", 7,
                                         spec("exchange"), NOW)
    assert result.ok and fake.gaps["exchange"] is None and fake.cursors["exchange"] == NOW


async def test_refused_coin_is_skipped_and_a_rate_limit_is_not(fake, monkeypatch):
    codes = {"BTC": 10001, "USDT": 10006}

    class Refusing(Orders):
        async def query(self, path, **params):
            if code := codes.get(params.get("fromCoin")):
                raise bybit.BybitError(path, code, "refused")
            return await super().query(path, **params)

    monkeypatch.setattr(bybit_ledger, "MAX_PAGES", 1)
    fake.gaps["exchange"] = {"code": 10001, "since": 1, "done": [], "failed": []}
    reader = Refusing([order("1", "BTC"), order("2", "BTC")], lost=1)
    limited = await bybit_ledger._guarded(reader, "s", 7, spec("exchange"), NOW)
    assert limited.ret_code == 10006 and fake.gaps["exchange"]["failed"] == [["fromCoin", "BTC"]]
    codes.pop("USDT")
    for _ in range(3):
        await bybit_ledger._guarded(reader, "s", 7, spec("exchange"), NOW)
    gap = fake.gaps["exchange"]
    assert gap["failed"] == [["fromCoin", "BTC"]] and ["fromCoin", "USDT"] in gap["done"]


@pytest.mark.parametrize("change, state", [
    ({}, "complete"), ({"kv": {"rev": 1, "gap": {"code": 1}}}, "unconfirmed"), ({"kv": '{"resume": {"token": "2"}}'}, "reading"),
    ({"cursor_ms": NOW - bybit_ledger.DAY}, "reading"), ({"cursor_ms": None}, "reading"),
    ({"ret_msg": "TimeoutError"}, "refused"), ({"ret_code": 10005}, "refused"),
    ({"ret_code": 10005, "kv": {"gap": {"code": 1}}}, "unconfirmed")])
async def test_only_a_fully_read_endpoint_is_complete(change, state):
    row = {"kv": {"rev": 1}, "ret_msg": None, "ret_code": None, "cursor_ms": NOW - bybit_ledger.OVERLAP,
           "last_attempt_at": datetime.fromtimestamp(NOW / 1000, UTC).replace(tzinfo=None)}
    assert bybit_history.endpoint_state({**row, **change}) == state


def pay_purchase(ref="fixture-cursor", **changes):
    return {"showBusiType": "fundingAccountRecordBybitpay", "showBusiTypeEn": "Bybit Pay",
            "descriptionEn": "Purchase", "ioDirection": "O", "currcCursor": ref,
            "currency": "USDT", "txnAmt": "7.125", "createTime": str(NOW // 1000 - 1),
            "memberId": "fixture-account", **changes}


async def test_funding_pay_reads_seconds_and_paginates_over_non_candidates(fake, monkeypatch):
    monkeypatch.setattr(bybit, "account_scope", lambda: "scope")
    fake.cursors["funding_pay"] = NOW - bybit_ledger.DAY
    row = pay_purchase()
    earn = {**row, "showBusiType": "fundingAccountRecordEarn", "showBusiTypeEn": "Earn",
            "descriptionEn": "Redemption", "ioDirection": "I", "currcCursor": "earn"}
    timeout = {**row, "descriptionEn": "Timeout", "currcCursor": "timeout"}
    refund = {**row, "descriptionEn": "Refund", "ioDirection": "I", "currcCursor": "refund"}
    def handler(path, params):
        assert path == "/v5/asset/fundinghistory"
        if params.get("cursor") == "next":
            return {"list": [row, row, refund], "nextPageCursor": ""}
        return {"list": [earn, timeout], "nextPageCursor": "next"}

    reader = FakeReader(handler)
    result = await bybit_ledger._endpoint(reader, "scope", 7, spec("funding_pay"), NOW)
    assert result.ok and result.cursor_ms == NOW - bybit_ledger.OVERLAP
    assert len(reader.calls) == 2 and reader.calls[1][1]["cursor"] == "next"
    params = reader.calls[0][1]
    assert params == {"limit": 100, "createTimeFrom": str(NOW // 1000 - 86400), "createTimeTo": str(NOW // 1000)}
    op, = fake.ops.values()
    assert op.external_hash.startswith(bybit_pay.PREFIX) and "fixture-cursor" not in op.external_hash
    assert op.amount == Decimal("-7.125") and op.currency == "USDT" and op.op_type == "transaction_log"
    assert op.at == datetime.fromtimestamp(NOW // 1000 - 1, UTC)
    assert "memberId" not in op.raw and "currcCursor" not in op.raw and "status" not in op.raw
    assert bybit_pay.parse(pay_purchase("other")).external_hash != op.external_hash
    assert bybit_pay.parse(pay_purchase(txnAmt="-7.125")).amount == op.amount
    monkeypatch.setattr(bybit, "account_scope", lambda: "new-scope")
    assert bybit_pay.parse(row).external_hash != op.external_hash
    # Existing 7-day window bound remains in seconds even across rounding.
    window = bybit_ledger._open(spec("funding_pay"), NOW - 30 * bybit_ledger.DAY + 999, NOW)
    args = bybit_ledger._params(spec("funding_pay"), window)
    assert 0 < int(args["createTimeTo"]) - int(args["createTimeFrom"]) <= 7 * 86400


async def test_funding_pay_first_pass_reads_the_recent_window_then_catches_up(fake, monkeypatch):
    monkeypatch.setattr(bybit, "account_scope", lambda: "scope")
    monkeypatch.setattr(bybit_ledger, "MAX_WINDOWS", 1)
    reader = FakeReader(lambda path, params: {"list": [pay_purchase()]})
    result = await bybit_ledger._endpoint(reader, "scope", 7, spec("funding_pay"), NOW)
    starts = [int(p["createTimeFrom"]) for _, p in reader.calls]
    week = 7 * 86400
    assert starts[0] == NOW // 1000 - week + 1  # newest window first
    assert starts[1] == NOW // 1000 - 365 * 86400  # then the old history on the same cursor
    assert result.ok and len(fake.ops) == 1 and fake.cursors["funding_pay"] > NOW - 366 * bybit_ledger.DAY
    reader.calls.clear()
    await bybit_ledger._endpoint(reader, "scope", 7, spec("funding_pay"), NOW)
    assert int(reader.calls[0][1]["createTimeFrom"]) > starts[1]  # a cursor exists: no recent pre-read


async def test_only_funding_pay_is_read_when_the_ledger_is_off(fake, monkeypatch):
    reader = FakeReader(lambda path, params: {"list": [], "rows": [], "orderBody": []})

    class Context:
        async def __aenter__(self):
            return reader

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(bybit_ledger.bybit, "account_scope", lambda: "scope")
    monkeypatch.setattr(bybit_ledger.bybit, "reader", Context)
    monkeypatch.setattr(bybit_worker.bybit_setup, "active", nullcontext)
    monkeypatch.setenv("FINANCE_SYNC", "inproc")
    monkeypatch.setenv("FINANCE_BYBIT_LEDGER", "off")
    await bybit_worker.ledger_tick()
    assert {path for path, _ in reader.calls} == {"/v5/asset/fundinghistory"}
    assert [key for key, _ in fake.records] == ["funding_pay"]
    reader.calls.clear()
    fake.records.clear()
    monkeypatch.setenv("FINANCE_BYBIT_LEDGER", "on")  # the ledger covers funding_pay in the same single pass
    await bybit_worker.ledger_tick()
    assert {key for key, _ in fake.records} == {s.key for s in bybit_ledger.ENDPOINTS}
    assert [key for key, _ in fake.records].count("funding_pay") == 1


async def test_funding_pay_refusal_or_bad_shape_never_marks_complete(fake, monkeypatch):
    monkeypatch.setattr(bybit, "account_scope", lambda: "scope")
    def denied(path, _params):
        raise bybit.BybitError(path, 10005, "Permission denied")
    result = await bybit_ledger._guarded(FakeReader(denied), "scope", 7, spec("funding_pay"), NOW)
    assert not result.ok and result.missing_permission == "Assets: Read"
    result = await bybit_ledger._guarded(FakeReader(lambda *_: {}), "scope", 7, spec("funding_pay"), NOW)
    assert not result.ok and not fake.ops and "funding_pay" not in fake.cursors
    bad = pay_purchase(txnAmt="0.000000001")  # existing numeric scale cannot preserve this exactly
    result = await bybit_ledger._guarded(FakeReader(lambda *_: {"list": [bad]}), "scope", 7, spec("funding_pay"), NOW)
    assert not result.ok and not fake.ops and "funding_pay" not in fake.cursors


async def test_newest_funding_keeps_paging_past_filtered_physical_rows(fake, monkeypatch):
    monkeypatch.setenv("FINANCE_BYBIT_BACKFILL_DAYS", "1")
    monkeypatch.setattr(bybit, "account_scope", lambda: "scope")
    purchase = pay_purchase()
    earn = {**purchase, "showBusiType": "fundingAccountRecordEarn", "showBusiTypeEn": "Earn",
            "descriptionEn": "Redemption", "ioDirection": "I", "currcCursor": "fixture-earn"}
    reader = FakeReader(lambda path, params: {"list": [purchase]} if params.get("cursor") == "later"
                        else {"list": [earn], "nextPageCursor": "later"})
    position = SyncPosition(gap={"code": 1})
    imported, saved = await bybit_ledger._newest(reader, "scope", 7, spec("funding_pay"), position, NOW)
    assert imported == 1 and len(fake.ops) == 1 and len(reader.calls) == 2
    assert reader.calls[1][1]["cursor"] == "later"
    assert saved.gap is None and saved.cursor_ms == NOW - bybit_ledger.OVERLAP


async def test_newest_funding_bad_list_does_not_close_gap(fake, monkeypatch):
    monkeypatch.setenv("FINANCE_BYBIT_BACKFILL_DAYS", "1")
    monkeypatch.setattr(bybit, "account_scope", lambda: "scope")
    position = SyncPosition(gap={"code": 1})
    for result in ({}, {"list": None}, {"list": {"unexpected": "value"}}):
        with pytest.raises(ValueError, match="funding history list unavailable"):
            await bybit_ledger._newest(FakeReader(lambda *_, result=result: result), "scope", 7, spec("funding_pay"), position, NOW)
    assert not fake.ops and "funding_pay" not in fake.cursors
