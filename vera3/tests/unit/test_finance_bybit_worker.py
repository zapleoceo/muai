"""The hourly worker uses the same protected setup and idempotent importer as the console."""
import asyncio
from datetime import date
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console.finance import (
    bybit,
    bybit_setup,
    bybit_sync,
    bybit_worker,
    ledger,
)
from dashboard.console.studio_team import state as st

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("API_KEY", "API_SECRET", "PRIVATE_KEY_B64", "PRIVATE_KEY_FILE"):
        monkeypatch.delenv("VERA_BYBIT_" + name, raising=False)
    monkeypatch.setenv("TOKEN_SECRET", "s" * 40)
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 1))


def response(total):
    return {"configured": True, "scope": "all", "total_usd": total,
            "transactions": [], "errors": []}


async def test_connect_wakes_worker_and_replicas_share_deadline(sqlite_db, monkeypatch):
    remote = AsyncMock(side_effect=[response("1"), response("2"), response("3"), response("4")])
    monkeypatch.setattr(bybit, "snapshot", remote)
    assert await bybit_worker.tick() == bybit_worker.RETRY
    app = console_app()
    wake = app.state.bybit_wake = asyncio.Event()
    async with client(app) as c:
        assert (await c.post("/console/api/finance/bybit/prepare", json={})).status_code == 200
        assert await bybit_worker.tick() == bybit_worker.RETRY
        remote.assert_not_awaited()
        assert not wake.is_set()
        result = await c.post("/console/api/finance/bybit/connect", json={"api_key": "".join(('fixture-', 'key-1234', '56'))})
        assert result.status_code == 200 and wake.is_set()
    assert await bybit_worker.tick() == bybit_worker.HOUR
    assert remote.await_count == 3
    assert remote.await_args_list[2].args[1] == remote.await_args_list[1].args[0]
    assert not bybit.configured()
    assert 0 < await bybit_worker.tick() <= bybit_worker.HOUR
    assert remote.await_count == 3
    async with bybit_setup.active():
        assert (await bybit_sync.status())["snapshot_saved"]
        key = bybit.account_scope() + "/2026-01"
        await st.put(bybit_worker.STORE, key, {"due": 0})
    await bybit_worker.tick()
    assert remote.await_count == 4
    assert not await st.rows(ledger.STORE)


@pytest.mark.parametrize("error", sorted(bybit_sync.UNREAD))
async def test_an_unfinished_month_is_read_again_soon(sqlite_db, monkeypatch, error):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 7))
    monkeypatch.setenv("VERA_BYBIT_API_KEY", "fixture-key")
    monkeypatch.setenv("VERA_BYBIT_API_SECRET", "fixture-secret")
    monkeypatch.setattr(bybit, "snapshot", AsyncMock(return_value={**response("1"), "errors": [error]}))
    assert await bybit_worker.tick() == bybit_worker.RETRY


async def test_an_unfinished_previous_month_is_not_left_for_an_hour(sqlite_db, monkeypatch):
    monkeypatch.setenv("VERA_BYBIT_API_KEY", "fixture-key")
    monkeypatch.setenv("VERA_BYBIT_API_SECRET", "fixture-secret")
    monkeypatch.setattr(bybit, "snapshot", AsyncMock(side_effect=[
        response("10"), {**response("10"), "errors": ["partial"]}]))
    assert await bybit_worker.tick() == bybit_worker.RETRY


async def test_worker_handles_failure_wake_and_cancel(monkeypatch):
    reached = asyncio.Event()
    wake = asyncio.Event()

    async def tick():
        if not reached.is_set():
            reached.set()
            raise ValueError
        await asyncio.sleep(30)

    fake = AsyncMock(side_effect=tick)
    monkeypatch.setattr(bybit_worker, "tick", fake)
    task = asyncio.create_task(bybit_worker.loop(wake))
    try:
        await asyncio.wait_for(reached.wait(), timeout=2)
        wake.set()
        async with asyncio.timeout(2):
            while fake.await_count < 2:
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()


async def test_rollover_failure_does_not_remove_current_report(sqlite_db, monkeypatch):
    monkeypatch.setenv("VERA_BYBIT_API_KEY", "fixture-key")
    monkeypatch.setenv("VERA_BYBIT_API_SECRET", "fixture-secret")
    monkeypatch.setattr(bybit, "snapshot", AsyncMock(side_effect=[response("10"), ValueError()]))
    assert await bybit_worker.tick() == bybit_worker.RETRY
    assert (await bybit_sync.status())["snapshot_saved"]
