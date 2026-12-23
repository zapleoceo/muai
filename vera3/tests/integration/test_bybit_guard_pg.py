"""PostgreSQL: один читатель ключа Bybit на все процессы. Биржа не вызывается."""
from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator

import asyncpg
import pytest
import pytest_asyncio
from dashboard.console.finance import bybit_guard, bybit_ledger
from sqlalchemy.engine import make_url
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.finance.repo import SyncPosition

SCOPE = "a" * 64
LOCK = "SELECT pg_advisory_xact_lock($1)"


@pytest_asyncio.fixture
async def other() -> AsyncIterator[asyncpg.Connection]:
    """Второй процесс со своим соединением."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    await close_engine()
    await init_engine(url)
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
    yield conn
    if not conn.is_closed():
        await conn.close()
    await close_engine()


@pytest.mark.asyncio
async def test_two_processes_never_read_one_key_together(other):
    async with other.transaction():
        await other.execute(LOCK, bybit_guard.lock_key(SCOPE))
        with pytest.raises(bybit_guard.Busy):
            async with bybit_guard.hold(SCOPE):
                pytest.fail("ключ занят")
        started = time.monotonic()
        with pytest.raises(bybit_guard.Busy):
            async with bybit_guard.hold(SCOPE, wait_s=0.2):
                pytest.fail("ключ занят")
        assert time.monotonic() - started < 5
        async with bybit_guard.hold("b" * 64):  # другой ключ не ждёт
            pass
    async with bybit_guard.hold(SCOPE):
        assert not await other.fetchval("SELECT pg_try_advisory_xact_lock($1)", bybit_guard.lock_key(SCOPE))
    assert await other.fetchval("SELECT pg_try_advisory_xact_lock($1)", bybit_guard.lock_key(SCOPE))


@pytest.mark.asyncio
async def test_key_is_free_after_a_crash_an_error_and_a_cancel(other):
    held = other.transaction()
    await held.start()
    await other.execute(LOCK, bybit_guard.lock_key(SCOPE))
    other.terminate()  # процесс упал: соединение оборвано без отката
    async with bybit_guard.hold(SCOPE, wait_s=5):
        pass
    with pytest.raises(ValueError):
        async with bybit_guard.hold(SCOPE):
            raise ValueError
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1), bybit_guard.hold(SCOPE):
            await asyncio.sleep(10)
    async with bybit_guard.hold(SCOPE, wait_s=5):
        pass


@pytest.mark.asyncio
async def test_history_yields_to_a_waiting_card_between_pages(other, monkeypatch):
    stored, waited, cards = [], [], []

    class Repo:
        async def upsert_operations(self, account, ops):
            stored.extend(ops)
            return len(ops)

        async def save_position(self, source, scope, endpoint, new):
            return new

    async def card():
        started = time.monotonic()
        async with bybit_guard.hold(SCOPE, wait_s=5):
            waited.append(time.monotonic() - started)
            await asyncio.sleep(1)

    class Reader:
        async def query(self, path, **params):
            assert not cards, "вторая страница прочитана при занятом ключе"
            cards.append(asyncio.create_task(card()))
            await asyncio.sleep(0.3)  # карта уже ждёт, страница ещё читается
            assert not waited
            return {"list": [{"id": "x", "transactionTime": "1700000000000", "change": "1", "currency": "USDT"}],
                    "nextPageCursor": "next"}

    monkeypatch.setattr(bybit_ledger, "repo", Repo())
    monkeypatch.setattr(bybit_ledger, "PAUSE", 0.1)
    spec = next(e for e in bybit_ledger.ENDPOINTS if e.key == "transaction_log")
    with pytest.raises(bybit_guard.Busy):
        await bybit_ledger._pages(Reader(), SCOPE, 7, spec, SyncPosition(
            resume={"start": 0, "end": 1, "opened": 1, "token": ""}))
    await asyncio.gather(*cards)
    assert len(stored) == 1 and waited[0] < 2  # страница сохранена, карта ждала один запрос
