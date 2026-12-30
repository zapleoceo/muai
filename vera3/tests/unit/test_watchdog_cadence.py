"""Watchdog schedules are independent, but share shutdown and ownership."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard import loops_owner
from dashboard import watchdog_loop as wd
from dashboard.loops import Loops, Spec
from dashboard.watchdog_loop import WatchdogStep
from test_office_janitor_service import DEPLOYED, enforce, messages_for, seed
from test_pult_loops import Lock
from vera_shared.office.janitor import service
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def until(ready: Callable[[], bool]) -> None:
    async with asyncio.timeout(3):
        while not ready():
            await asyncio.sleep(0)


async def test_slow_http_does_not_delay_pm_or_replay_missed_periods(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0
    wake = asyncio.Event()
    calls: list[tuple[str, int]] = []
    resting: list[int] = []

    async def sleep(seconds: float) -> None:
        target = now + seconds
        if seconds > 0:
            resting.append(now)
        await asyncio.sleep(0)
        while now < target:
            await wake.wait()

    def advance(at: int) -> None:
        nonlocal now
        now = at
        wake.set()
        wake.clear()

    async def run(name: str) -> None:
        calls.append((name, now))
        if name == "janitor" and now == 0:
            await sleep(90)

    plan = [WatchdogStep(step.name, lambda name=step.name: run(name), step.timeout_s, step.every)
            for step in wd.steps(janitor_every=2, clip_retention_every=3)]
    monkeypatch.setattr(wd, "_clock", lambda: now)
    monkeypatch.setattr(wd, "pause", sleep)
    monkeypatch.setattr(wd, "steps", lambda *_: plan)
    task = asyncio.create_task(wd.watchdog_loop())
    try:
        # Do not advance the fake clock while either lane is between steps.
        await until(lambda: resting.count(0) == 2)
        advance(60)
        await until(lambda: 60 in resting)
        assert not any(name == "mail_intake" for name, _ in calls)
        advance(90)
        await until(lambda: 90 in resting)
        advance(120)
        await until(lambda: resting.count(120) == 2)
        # A stalled event loop wakes late. Run one overdue pass, then resume the original phase.
        advance(315)
        await until(lambda: resting.count(315) == 2)
        advance(360)
        await until(lambda: resting.count(360) == 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    def starts(name: str) -> list[int]:
        return [at for step, at in calls if step == name]

    assert starts("office_reconcile") == [0, 60, 120, 315, 360]
    assert starts("janitor") == [0, 120, 315, 360]
    assert starts("ci_incidents") == [90, 120, 315, 360]
    assert starts("mail_intake") == starts("github_revisions") == [90, 120, 315, 360]
    assert starts("clip_retention") == [0, 315, 360]


async def test_io_timeout_and_failure_do_not_skip_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    finished = asyncio.Event()
    cancelled = asyncio.Event()

    async def hang() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def done() -> None:
        finished.set()

    plan = [WatchdogStep("office_reconcile", AsyncMock(), 1),
            WatchdogStep("janitor", hang, 0.01),
            WatchdogStep("mail_intake", AsyncMock(side_effect=OSError), 1),
            WatchdogStep("ci_incidents", done, 1)]
    monkeypatch.setattr(wd, "steps", lambda *_: plan)
    loops = Loops([Spec("room-watchdog", wd.watchdog_loop)])
    try:
        await asyncio.wait_for(finished.wait(), 3)
        assert cancelled.is_set()
        assert not loops.stale()
    finally:
        await loops.cancel()


async def test_finish_waits_for_first_http_step_while_pm_rests(monkeypatch: pytest.MonkeyPatch) -> None:
    started, release, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def request() -> None:
        started.set()
        await release.wait()
        ended.set()

    pm = AsyncMock()
    intake = AsyncMock()
    plan = [WatchdogStep("office_reconcile", pm, 1), WatchdogStep("janitor", request, 10),
            WatchdogStep("mail_intake", intake, 1)]
    monkeypatch.setattr(wd, "steps", lambda *_: plan)
    loops = Loops([Spec("room-watchdog", wd.watchdog_loop)])
    await asyncio.wait_for(started.wait(), 3)
    stopping = asyncio.create_task(loops.finish(3))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    release.set()
    await stopping
    assert ended.is_set()
    pm.assert_awaited_once()
    intake.assert_not_awaited()


async def test_second_owner_rechecks_overdue_work_without_another_notice(
    sqlite_db: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed()
    await enforce()
    lock = Lock()
    monkeypatch.setattr(loops_owner, "ownership", lock.ownership)
    monkeypatch.setattr(loops_owner, "RETRY_S", 0.01)
    monkeypatch.setattr(service, "pr_statuses", AsyncMock(side_effect=lambda refs, **_: dict.fromkeys(refs, DEPLOYED)))
    late = utc_naive_now() + timedelta(hours=8)
    passes: list[int] = []

    async def check() -> None:
        result = await service.run_once(late)
        passes.append(len(result["verdicts"]))

    pm = AsyncMock()
    plan = [WatchdogStep("office_reconcile", pm, 10), WatchdogStep("janitor", check, 10)]
    monkeypatch.setattr(wd, "steps", lambda *_: plan)

    def specs() -> list[Spec]:
        return [Spec("room-watchdog", wd.watchdog_loop)]

    owners = [loops_owner.Owner(specs) for _ in range(2)]
    try:
        await until(lambda: len(passes) == 1)
        assert len(lock.holders) == 1
        lock.holders[0].set()
        await until(lambda: len(passes) == 2)
        assert len(lock.holders) == pm.await_count == 2
        assert passes == [2, 0]
        assert len(await messages_for("done-pr")) == 1
    finally:
        await asyncio.gather(*(owner.stop() for owner in owners))
