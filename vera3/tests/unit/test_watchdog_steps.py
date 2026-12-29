"""Шаги надзора: срок у каждого, сбой одного не останавливает остальные, отмена не глотается."""
from __future__ import annotations

import asyncio
import logging

import pytest
from dashboard import watchdog_loop
from dashboard.watchdog_loop import WatchdogStep, run_step, steps


def test_steps_are_one_list_with_name_timeout_and_period():
    plan = steps(janitor_every=7, clip_retention_every=11)
    assert [s.name for s in plan] == [
        "pm_presence", "machine_leads", "personal_wait", "room_watchdog", "absent_responsible", "blocked_dispatch",
        "office_reconcile", "janitor", "mail_intake", "ci_incidents",
        "forget_sessions", "clip_retention", "github_revisions", "dot_subscription"]
    assert all(s.timeout_s > 0 for s in plan)
    every = {s.name: s.every for s in plan}
    assert every["janitor"] == 7 and every["ci_incidents"] == 7 and every["clip_retention"] == 11
    assert every["dot_subscription"] == 10
    assert {n for n, e in every.items() if e != 1} == {
        "janitor", "ci_incidents", "clip_retention", "dot_subscription"}


@pytest.mark.asyncio
async def test_timeout_is_logged_with_name_and_duration(caplog):
    async def hangs():
        await asyncio.sleep(10)

    with caplog.at_level(logging.ERROR, logger=watchdog_loop.__name__):
        assert await run_step(WatchdogStep("slow_one", hangs, 0.05)) is False
    message = caplog.records[-1].getMessage()
    assert "slow_one" in message and "timed out after" in message and "limit 0.05s" in message


@pytest.mark.asyncio
async def test_failure_is_logged_with_name_and_duration(caplog):
    async def breaks():
        raise RuntimeError("БД легла")

    with caplog.at_level(logging.ERROR, logger=watchdog_loop.__name__):
        assert await run_step(WatchdogStep("broken_one", breaks, 5)) is False
    record = caplog.records[-1]
    assert "broken_one" in record.getMessage() and "failed after" in record.getMessage()
    assert record.exc_info is not None


@pytest.mark.asyncio
async def test_own_timeout_error_of_a_step_is_a_failure_not_a_deadline(caplog):
    async def own_timeout():
        raise TimeoutError("upstream")

    with caplog.at_level(logging.ERROR, logger=watchdog_loop.__name__):
        assert await run_step(WatchdogStep("upstream_one", own_timeout, 5)) is False
    assert "failed after" in caplog.records[-1].getMessage()


@pytest.mark.asyncio
async def test_cancelled_error_is_not_swallowed():
    async def cancelled():
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_step(WatchdogStep("cancel_me", cancelled, 5))


@pytest.mark.asyncio
async def test_stop_during_a_step_cancels_the_loop(monkeypatch):
    started = asyncio.Event()

    async def hangs():
        started.set()
        await asyncio.sleep(10)

    monkeypatch.setattr(watchdog_loop, "steps", lambda *_: [WatchdogStep("hang", hangs, 30)])
    task = asyncio.create_task(watchdog_loop.watchdog_loop(interval_s=0))
    await started.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()


@pytest.mark.asyncio
async def test_hung_and_broken_steps_do_not_stop_the_rest(monkeypatch):
    ran: list[str] = []

    async def hangs():
        ran.append("hang")
        await asyncio.sleep(10)

    async def breaks():
        ran.append("break")
        raise RuntimeError("сбой")

    async def fine():
        ran.append("fine")
        if ran.count("fine") == 2:
            raise asyncio.CancelledError  # конец теста после второго прохода

    plan = [WatchdogStep("hang", hangs, 0.05), WatchdogStep("break", breaks, 5),
            WatchdogStep("fine", fine, 5)]
    monkeypatch.setattr(watchdog_loop, "steps", lambda *_: plan)
    with pytest.raises(asyncio.CancelledError):
        await watchdog_loop.watchdog_loop(interval_s=0)
    assert ran == ["hang", "break", "fine"] * 2
