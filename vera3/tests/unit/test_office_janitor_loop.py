"""Сторож карточек идёт в цикле сторожа задач раз в JANITOR_EVERY и не роняет его."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from dashboard import watchdog_loop

pytestmark = pytest.mark.asyncio


async def test_janitor_runs_every_nth_tick_and_its_crash_is_contained(monkeypatch):
    ticks: list[str] = []

    async def watchdog_once():
        ticks.append("w")
        if ticks.count("w") == 5:
            raise asyncio.CancelledError

    async def janitor_once():
        ticks.append("j")
        raise RuntimeError("GitHub лёг")

    monkeypatch.setattr(watchdog_loop, "run_once", watchdog_once)
    monkeypatch.setattr(watchdog_loop, "janitor_once", janitor_once)
    monkeypatch.setattr(watchdog_loop, "purge_expired_clips", AsyncMock())
    monkeypatch.setattr(watchdog_loop, "archive_inactive", AsyncMock(return_value={}))
    with pytest.raises(asyncio.CancelledError):
        await watchdog_loop.watchdog_loop(interval_s=0, janitor_every=2)
    assert "".join(ticks) == "wjwwjww"  # проходы 0 и 2, падение сторожа не мешает


async def test_clip_retention_runs_every_nth_tick_and_its_crash_is_contained(monkeypatch):
    ticks: list[str] = []

    async def watchdog_once():
        ticks.append("w")
        if ticks.count("w") == 5:
            raise asyncio.CancelledError

    async def janitor_once():
        return None

    async def purge():
        ticks.append("r")
        raise RuntimeError("БД легла")

    monkeypatch.setattr(watchdog_loop, "run_once", watchdog_once)
    monkeypatch.setattr(watchdog_loop, "janitor_once", janitor_once)
    monkeypatch.setattr(watchdog_loop, "purge_expired_clips", purge)
    monkeypatch.setattr(watchdog_loop, "archive_inactive", AsyncMock(return_value={}))
    with pytest.raises(asyncio.CancelledError):
        await watchdog_loop.watchdog_loop(interval_s=0, janitor_every=99,
                                          clip_retention_every=3)
    assert "".join(ticks) == "wrwwwrw"  # проходы 0 и 3, падение чистки не мешает
