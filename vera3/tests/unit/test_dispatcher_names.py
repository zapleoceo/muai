"""X1 шаг 2: имя и режим переключаются одним условием; нет окон «оба выключены» и «оба пишут»."""
from __future__ import annotations

import asyncio
import itertools
from unittest.mock import AsyncMock, patch

import pytest
from dashboard.console.inbox import delivery, worker
from vera_shared.office import dispatcher_names as names
from vera_shared.office import task_intake


@pytest.fixture(autouse=True)
def _pulse(monkeypatch):
    monkeypatch.delenv("DISPATCHER_MODE", raising=False)
    monkeypatch.setattr(names, "pulse_age", lambda: None)


def test_both_names_deliverable_same_principal():
    assert {names.LEGACY_DISPATCHER, names.SERVER_DISPATCHER} <= set(delivery.PRINCIPALS)
    assert delivery.PRINCIPALS["Acer_Dispatcher"] == delivery.PRINCIPALS["Server_Dispatcher"]


@pytest.mark.parametrize("mode", ["", "off", "shadow", "LIVE ", "live", "typo"])
@pytest.mark.parametrize("age", [None, -1.0, 0.0, 59.0, 61.0])
def test_truth_table_name_and_legacy_never_diverge(monkeypatch, mode, age):
    monkeypatch.setenv("DISPATCHER_MODE", mode)
    monkeypatch.setattr(names, "pulse_age", lambda: age)
    new = names.new_active()
    assert new == (mode.strip().lower() == "live" and age is not None and 0 <= age <= 60)
    assert names.dispatcher_name() == (names.SERVER_DISPATCHER if new else names.LEGACY_DISPATCHER)
    assert names.legacy_may_run() is (not new)
    assert new or names.legacy_may_run()  # никогда оба выключены
    assert not (new and names.legacy_may_run())  # никогда оба пишут


def test_live_without_pulse_keeps_old_name_and_old_loop(monkeypatch):
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    assert names.dispatcher_name() == "Acer_Dispatcher" and names.legacy_may_run()
    assert task_intake.route_for().responsible == "Acer_Dispatcher"


def test_live_with_pulse_flips_name_and_yields_legacy(monkeypatch):
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    monkeypatch.setattr(names, "pulse_age", lambda: 3.0)
    assert task_intake.route_for().responsible == "Server_Dispatcher"
    assert not names.legacy_may_run()


def test_new_stops_pulse_old_resumes(monkeypatch):
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    states = []
    for age in (3.0, 120.0):
        monkeypatch.setattr(names, "pulse_age", lambda a=age: a)
        states.append(names.legacy_may_run())
    assert states == [False, True]


def _run(env: dict[str, str]) -> int:
    started = []

    async def fake_legacy() -> None:
        started.append(1)

    async def fake_serve() -> None:
        return None
    with patch.dict("os.environ", env, clear=False), \
         patch.object(worker, "_legacy", fake_legacy), \
         patch("dashboard.console.inbox.server.serve", AsyncMock(side_effect=fake_serve)):
        asyncio.run(worker.loop())
    return len(started)


def test_legacy_flag_still_kills_loop():
    assert _run({"INBOX_LEGACY_TICK": "on"}) == 1
    assert _run({"INBOX_LEGACY_TICK": "off"}) == 0


def test_legacy_loop_skips_tick_while_new_active(monkeypatch):
    ticks = []
    sleeps = iter(itertools.count())

    async def fake_tick() -> int:
        ticks.append(1)
        return 0

    async def fake_sleep(_: float) -> None:
        if next(sleeps) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setenv("DISPATCHER_MODE", "live")
    monkeypatch.setattr(names, "pulse_age", lambda: 1.0)
    with patch.object(worker, "tick", fake_tick), patch.object(worker.asyncio, "sleep", fake_sleep), \
         pytest.raises(asyncio.CancelledError):
        asyncio.run(worker._legacy())
    assert ticks == []
