"""Фоновые циклы Пульта: один владелец, потеря замка, остановка после шага, отметка каждого цикла, переключатель."""
from __future__ import annotations

import asyncio
import re
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from dashboard import app, background, loops, loops_owner, pult_worker, threads_worker
from dashboard.loops import Loops, Spec, pause
from dashboard.loops_owner import Owner

ROOT = Path(__file__).resolve().parents[2]


class Work:
    """Цикл из шагов: шаг ждёт `go`, между шагами отдых."""

    def __init__(self, rest: float = 3600) -> None:
        self.go, self.started, self.done, self.cut, self.rest = asyncio.Event(), 0, 0, 0, rest

    async def loop(self) -> None:
        while True:
            self.started += 1
            try:
                await self.go.wait()
            except asyncio.CancelledError:
                self.cut += 1
                raise
            self.done += 1
            await pause(self.rest)


class Lock:
    """Замок базы на два процесса: второй ждёт, пока первый не отпустит или не потеряет соединение."""

    def __init__(self) -> None:
        self.free, self.holders = asyncio.Lock(), []

    @asynccontextmanager
    async def ownership(self):
        async with self.free:
            lost = asyncio.Event()
            self.holders.append(lost)
            yield lost


async def soon(check) -> None:
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(0.005)


@pytest.fixture
def lock(monkeypatch) -> Lock:
    one = Lock()
    monkeypatch.setattr(loops_owner, "ownership", one.ownership)
    monkeypatch.setattr(loops_owner, "RETRY_S", 0.01)
    return one


@pytest.mark.asyncio
async def test_a_loop_runs_in_one_process_and_moves_on_stop_and_on_a_lost_lock(lock):
    first, second = Work(), Work()
    a = Owner(lambda: [Spec("x", first.loop)])
    await soon(lambda: first.started)
    b = Owner(lambda: [Spec("x", second.loop)])
    await asyncio.sleep(0.05)
    assert (first.started, second.started) == (1, 0) and b.stale() == []
    lock.holders[0].set()  # соединение первого пропало
    await soon(lambda: second.started)
    assert first.cut == 1  # остановлен раньше, чем начал второй
    await asyncio.sleep(0.05)
    assert first.started == 1  # вернулся и ждёт замок
    await b.stop()
    await soon(lambda: first.started == 2)
    await a.stop()


@pytest.mark.asyncio
async def test_a_stop_lets_the_step_end_and_does_not_start_another(lock):
    busy, resting = Work(rest=0), Work()
    resting.go.set()
    owner = Owner(lambda: [Spec("busy", busy.loop), Spec("resting", resting.loop)])
    await soon(lambda: busy.started and resting.done)
    stopping = asyncio.create_task(owner.stop(5))
    await asyncio.sleep(0.05)
    assert not stopping.done() and busy.cut == 0
    busy.go.set()
    await asyncio.wait_for(stopping, 2)
    assert (busy.started, busy.done, busy.cut, resting.started) == (1, 1, 0, 1)


@pytest.mark.asyncio
async def test_a_stop_does_not_wait_longer_than_the_grace(lock):
    hung = Work()
    owner = Owner(lambda: [Spec("hung", hung.loop)])
    await soon(lambda: hung.started)
    await asyncio.wait_for(owner.stop(0.05), 2)
    assert hung.cut == 1 and hung.done == 0


@pytest.mark.asyncio
async def test_a_stop_waits_for_every_task_of_a_loop():
    work = [Work(rest=0), Work(rest=0)]

    async def group() -> None:
        async with asyncio.TaskGroup() as tasks:
            for one in work:
                tasks.create_task(one.loop())

    for one in work:
        one.go.set()
    running = Loops([Spec("group", group)])
    await soon(lambda: all(one.done > 1 for one in work))
    for one in work:
        one.go.clear()
    await soon(lambda: all(one.started > one.done for one in work))
    stopping = asyncio.create_task(running.finish(5))
    await asyncio.sleep(0.02)
    for one in work:
        one.go.set()
    await asyncio.wait_for(stopping, 2)
    assert [one.cut for one in work] == [0, 0]


@pytest.mark.asyncio
async def test_health_names_the_loop_that_hung_or_died_and_not_the_others():
    async def dies() -> None:
        raise ValueError("private text")

    async def off() -> None:
        return

    good, hung = Work(rest=3600), Work()
    good.go.set()
    running = Loops([Spec("good", good.loop, 0.05), Spec("hung", hung.loop, 0.05), Spec("dead", dies), Spec("off", off)])
    await asyncio.sleep(0.1)
    assert running.stale() == ["hung", "dead"]
    await running.cancel()


@pytest.mark.asyncio
async def test_a_process_without_the_lock_is_healthy_only_for_a_while(lock, monkeypatch):
    async with lock.free:
        owner = Owner(list)
        assert owner.stale() == []
        monkeypatch.setattr(loops_owner, "WAIT_LIMIT_S", -1)
        assert owner.stale() == ["lock"]
        await owner.stop()


@pytest.mark.asyncio
async def test_the_dashboard_leaves_the_loops_to_the_service_only_by_the_setting(lock, monkeypatch):
    work = Work()
    monkeypatch.setattr(background, "specs", lambda _wake: [Spec("x", work.loop)])
    monkeypatch.setattr(app.finance_read_stats, "stop", AsyncMock())
    monkeypatch.setattr(app, "init_engine", AsyncMock())
    monkeypatch.setattr(app, "close_engine", AsyncMock())
    monkeypatch.setenv("PULT_LOOPS", "service")
    async with app.lifespan(app.app):
        await asyncio.sleep(0.05)
        assert work.started == 0
    monkeypatch.delenv("PULT_LOOPS")
    async with app.lifespan(app.app):
        await soon(lambda: work.started)
    assert work.cut == 1


@pytest.mark.asyncio
async def test_the_service_marks_its_health_and_ends_the_step(lock, monkeypatch, tmp_path):
    from vera_shared.db import engine

    work, beat = Work(rest=0), tmp_path / "alive"
    monkeypatch.setattr(background, "specs", lambda _wake: [Spec("x", work.loop, 0.1)])
    monkeypatch.setattr(pult_worker, "HEARTBEAT", beat)
    monkeypatch.setattr(pult_worker, "HEARTBEAT_EVERY", 0.01)
    monkeypatch.setattr(engine, "init_engine", AsyncMock())
    monkeypatch.setattr(engine, "close_engine", AsyncMock())
    stop = asyncio.Event()
    service = asyncio.create_task(pult_worker._work(stop))
    await soon(lambda: work.started and beat.exists())
    await asyncio.sleep(0.15)  # шаг завис
    beat.unlink()
    await asyncio.sleep(0.05)
    assert not beat.exists()
    stop.set()
    await asyncio.sleep(0.02)
    work.go.set()
    await asyncio.wait_for(service, 2)
    assert (work.done, work.cut) == (1, 0)


@pytest.mark.asyncio
async def test_every_loop_of_the_console_marks_its_rest(monkeypatch):
    """Новый цикл с `asyncio.sleep` вместо `pause` служба считала бы зависшим."""
    monkeypatch.setenv("FINANCE_BYBIT_LEDGER", "on")
    monkeypatch.setenv("FINANCIER", "on")
    monkeypatch.setenv("INSTAGRAM_DIRECT", "on")
    specs = background.specs(asyncio.Event())
    names = {spec.name for spec in specs}
    assert len(names) == len(specs) == 16
    assert [spec.start for spec in specs if spec.name == "threads-refresh"] == [threads_worker.loop]
    assert "office-dependency-ready" in names
    assert "office-dependency-replay" in names
    assert "office-pm" not in names
    folder = Path(loops.__file__).parent
    for file in ("threads_worker", "instagram_worker", "watchdog_loop", "dependency_ready", "console/prompt_nightly",
                 "console/office_telemetry",
                 "console/inbox/worker", "console/inbox/catchup", "console/inbox/finance_worker",
                 "console/studio_team/scheduler", "console/finance/bybit_worker", "console/finance/mono_sync",
                 "console/finance/fx_worker", "console/finance/letter_post", "console/finance/poster_sync"):
        assert "await pause(" in (folder / f"{file}.py").read_text(encoding="utf-8"), file


def test_an_idle_service_does_not_load_the_console():
    code = "import sys, dashboard.pult_worker; print([m for m in sys.modules if m.startswith(('sqlalchemy', 'fastapi'))])"
    path = f"import sys; sys.path[:0] = {sys.path!r}; "
    assert subprocess.run([sys.executable, "-c", path + code], capture_output=True, text=True, timeout=60,
                          check=True).stdout.strip() == "[]"


def test_the_service_is_given_more_time_than_the_step_grace():
    compose = (ROOT / "infra" / "docker-compose.yml").read_text(encoding="utf-8")
    block = re.search(r"^  pult-worker:\n(.*?)(?=^  \S|\Z)", compose, re.S | re.M)[1]
    assert int(re.search(r"stop_grace_period: (\d+)s", block)[1]) >= pult_worker.GRACE_S + 10
    assert "profiles" not in block  # одна настройка: служба есть всегда, работает по PULT_LOOPS


@pytest.mark.asyncio
async def test_assignment_recovery_stays_with_dashboard_in_service_mode(monkeypatch):
    work = Work()
    monkeypatch.setattr(app, "init_engine", AsyncMock())
    monkeypatch.setattr(app, "close_engine", AsyncMock())
    monkeypatch.setattr(app.background, "runs_in_console", lambda: False)
    monkeypatch.setattr(app.assignments, "recovery_loop", work.loop)
    monkeypatch.setattr(app.assignments, "stop", AsyncMock())
    monkeypatch.setattr(app.finance_read_stats, "stop", AsyncMock())
    monkeypatch.setattr(app.broker_api, "close", AsyncMock())
    async with app.lifespan(app.app):
        await soon(lambda: work.started)
    assert work.cut == 1
    app.assignments.stop.assert_awaited_once()
