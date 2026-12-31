"""Concurrent finance polls share synthetic source reads without stale results."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from dashboard.console.finance import review_queue

pytestmark = pytest.mark.asyncio


async def test_concurrent_polls_share_mark_and_recheck_afterwards(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def mark(month):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return str(calls)

    monkeypatch.setattr(review_queue, "_mark", mark)
    monkeypatch.setattr(review_queue, "_collect", AsyncMock(return_value=[{"open": True}]))
    readers = [asyncio.create_task(review_queue.read("2026-12")) for _ in range(12)]
    await entered.wait()
    release.set()
    results = await asyncio.gather(*readers)
    assert calls == 1
    assert all(result is results[0] for result in results)
    assert results[0]["count"] == 1
    assert (await review_queue.read("2026-12"))["cursor"] == "2"


async def test_cancelled_poll_does_not_restart_mark(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    mark = AsyncMock()

    async def blocked(month):
        await mark(month)
        entered.set()
        await release.wait()
        return "revision"

    monkeypatch.setattr(review_queue, "_mark", blocked)
    monkeypatch.setattr(review_queue, "_collect", AsyncMock(return_value=[{"open": True}]))
    reader = asyncio.create_task(review_queue.read("2026-12"))
    await entered.wait()
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    next_reader = asyncio.create_task(review_queue.read("2026-12"))
    await asyncio.sleep(0)
    release.set()
    assert (await next_reader)["count"] == 1
    assert mark.await_count == 1


async def test_failed_mark_is_retried_without_zero_result(monkeypatch):
    mark = AsyncMock(side_effect=[RuntimeError("synthetic source failure"), "fresh"])
    monkeypatch.setattr(review_queue, "_mark", mark)
    monkeypatch.setattr(review_queue, "_collect", AsyncMock(return_value=[{"open": True}]))
    with pytest.raises(RuntimeError, match="synthetic source failure"):
        await review_queue.read("2026-12")
    assert (await review_queue.read("2026-12"))["count"] == 1
    assert mark.await_count == 2


async def test_different_accounts_do_not_share_mark(monkeypatch):
    from contextvars import ContextVar

    account = ContextVar("synthetic_account", default="first")
    entered, release = asyncio.Event(), asyncio.Event()
    seen = []

    async def mark(month):
        seen.append(account.get())
        entered.set()
        await release.wait()
        return account.get()

    monkeypatch.setattr(review_queue.bybit, "account_scope", account.get)
    monkeypatch.setattr(review_queue, "_mark", mark)
    monkeypatch.setattr(review_queue, "_collect", AsyncMock(return_value=[]))
    first = asyncio.create_task(review_queue.read("2026-12"))
    await entered.wait()
    account.set("second")
    second = asyncio.create_task(review_queue.read("2026-12"))
    release.set()
    results = await asyncio.gather(first, second)
    assert [row["cursor"] for row in results] == ["first", "second"]
    assert seen == ["first", "second"]


async def test_the_desk_gets_the_ready_number_and_the_rebuild_follows(monkeypatch):
    rows = [{"open": True}]
    release = asyncio.Event()

    async def collect(month):
        await release.wait()
        return list(rows)

    mark = AsyncMock(return_value="1")
    monkeypatch.setattr(review_queue, "_mark", mark)
    monkeypatch.setattr(review_queue, "_collect", collect)
    release.set()
    assert (await review_queue.latest())["count"] == 1  # собирать ещё нечего: первый читатель ждёт
    release.clear()
    mark.return_value = "2"
    rows.append({"open": True})
    assert (await review_queue.latest())["count"] == 1
    assert (await review_queue.latest())["count"] == 1
    release.set()
    shelf = review_queue._shelves[asyncio.get_running_loop()]
    await shelf.refresh
    assert (await review_queue.latest())["count"] == 2
    await shelf.refresh


async def test_a_failed_rebuild_keeps_the_ready_number(monkeypatch, caplog):
    monkeypatch.setattr(review_queue, "_mark", AsyncMock(side_effect=["1", RuntimeError("synthetic")]))
    monkeypatch.setattr(review_queue, "_collect", AsyncMock(return_value=[{"open": True}]))
    await review_queue.latest()
    assert (await review_queue.latest())["count"] == 1
    await review_queue._shelves[asyncio.get_running_loop()].refresh
    assert "не пересобрана" in caplog.text


async def test_the_ready_number_of_another_account_is_not_shown(monkeypatch):
    scope = ["first"]
    monkeypatch.setattr(review_queue.bybit, "account_scope", lambda: scope[0])
    monkeypatch.setattr(review_queue, "_mark", AsyncMock(side_effect=lambda month: scope[0]))
    monkeypatch.setattr(review_queue, "_collect", AsyncMock(side_effect=[[{"open": True}], []]))
    assert (await review_queue.latest())["count"] == 1
    scope[0] = "second"
    assert (await review_queue.latest())["count"] == 0
