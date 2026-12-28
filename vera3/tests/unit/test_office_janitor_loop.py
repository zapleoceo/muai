"""Сторож карточек идёт в цикле сторожа задач раз в JANITOR_EVERY и не роняет его."""
from __future__ import annotations

import asyncio

import pytest
from dashboard import watchdog_loop

pytestmark = pytest.mark.asyncio


def _only_steps(monkeypatch, *names):
    original = watchdog_loop.steps
    monkeypatch.setattr(watchdog_loop, "steps", lambda *args: [
        step for step in original(*args) if step.name in names
    ])


async def test_janitor_runs_every_nth_tick_and_its_crash_is_contained(monkeypatch):
    ticks: list[str] = []

    async def intake_once():
        ticks.append("m")
        if ticks.count("m") == 4:
            raise asyncio.CancelledError

    async def janitor_once():
        ticks.append("j")
        raise RuntimeError("GitHub лёг")

    _only_steps(monkeypatch, "janitor", "mail_intake")
    monkeypatch.setattr(watchdog_loop, "_mail_intake", intake_once)
    monkeypatch.setattr(watchdog_loop, "janitor_once", janitor_once)
    with pytest.raises(asyncio.CancelledError):
        await watchdog_loop.watchdog_loop(interval_s=0, janitor_every=2)
    assert "".join(ticks) == "jmmjmm"  # проходы 0 и 2, приём писем продолжает работать


async def test_clip_retention_runs_every_nth_tick_and_its_crash_is_contained(monkeypatch):
    ticks: list[str] = []

    async def watchdog_once():
        ticks.append("w")
        if ticks.count("w") == 5:
            raise asyncio.CancelledError

    async def purge():
        ticks.append("r")
        raise RuntimeError("БД легла")

    _only_steps(monkeypatch, "room_watchdog", "clip_retention")
    monkeypatch.setattr(watchdog_loop, "run_once", watchdog_once)
    monkeypatch.setattr(watchdog_loop, "purge_expired_clips", purge)
    with pytest.raises(asyncio.CancelledError):
        await watchdog_loop.watchdog_loop(interval_s=0, janitor_every=99,
                                          clip_retention_every=3)
    assert "".join(ticks) == "wrwwwrw"  # проходы 0 и 3, падение чистки не мешает
