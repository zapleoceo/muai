"""Cloud pickup starts independently and survives a failed pass."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from vera_mcp import cloud_pickup_loop as loop

pytestmark = pytest.mark.asyncio


async def test_loop_survives_error_and_cancels_on_shutdown(monkeypatch):
    seen = asyncio.Event()
    count = 0

    async def one_pass():
        nonlocal count
        count += 1
        if count == 1:
            raise OSError("temporary")
        seen.set()

    monkeypatch.setattr(loop, "pickup_pass", one_pass)
    monkeypatch.setattr(loop, "POLL_S", 0.001)
    async with loop.cloud_pickup_running():
        await asyncio.wait_for(seen.wait(), 1)
    stopped = count
    await asyncio.sleep(0.01)
    assert count == stopped and count >= 2


async def test_cancel_during_pass_is_not_swallowed(monkeypatch):
    started = asyncio.Event()

    async def blocked():
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(loop, "pickup_pass", AsyncMock(side_effect=blocked))
    async with loop.cloud_pickup_running():
        await asyncio.wait_for(started.wait(), 1)
