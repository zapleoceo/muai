"""An idle refresh worker stays healthy and stops through the standard loop owner."""
from __future__ import annotations

import asyncio
import time

import pytest
from dashboard import threads_worker
from dashboard.loops import Loops, Spec
from vera_shared.threads.api import ThreadsError


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [False, True])
async def test_refresh_idle_is_healthy_and_stops_cleanly(monkeypatch, error):
    seen = asyncio.Event()

    async def refresh(api):
        seen.set()
        if error:
            raise ThreadsError("Provider unavailable")

    monkeypatch.setattr(threads_worker, "refresh", refresh)
    owner = Loops([Spec("threads-refresh", threads_worker.loop)])
    try:
        await asyncio.wait_for(seen.wait(), 2)
        await asyncio.sleep(0)
        later = time.monotonic() + 1801
        with monkeypatch.context() as patch:
            patch.setattr("dashboard.loops.time.monotonic", lambda: later)
            assert owner.stale() == []
    finally:
        await asyncio.wait_for(owner.finish(0.1), 2)
