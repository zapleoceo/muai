"""Exactly one process owns F8 when enabled. Neither process starts it by default."""

import asyncio
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from dashboard import app, background, loops_owner, watchdog_loop
from dashboard.console.finance import service


@asynccontextmanager
async def _owned():
    yield asyncio.Event()


def _quiet(monkeypatch):
    """Замок всегда наш, чужие циклы ничего не делают."""
    monkeypatch.setattr(loops_owner, "ownership", _owned)
    for module in (background.office_pm, background.inbox_worker, background.finance_inbox, background.mono_sync,
                   background.fx_worker, background.poster_sync, background.scheduler, background.prompt_nightly):
        monkeypatch.setattr(module, "loop", AsyncMock())
    monkeypatch.setattr(watchdog_loop, "watchdog_loop", AsyncMock())
    monkeypatch.setattr(background.office_telemetry, "office_telemetry_loop", AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "flag", "expected"), [
    ("inproc", "on", ["dashboard"]),
    ("service", "on", ["finance"]),
    ("inproc", "off", []),
    ("service", "wrong", []),
])
async def test_single_financier_owner(monkeypatch, mode, flag, expected):
    monkeypatch.setenv("FINANCE_SYNC", mode)
    monkeypatch.setenv("FINANCIER", flag)
    owners = []
    for module in (app, service):
        monkeypatch.setattr(module, "init_engine", AsyncMock())
        monkeypatch.setattr(module, "close_engine", AsyncMock())
    for module in (background.bybit_worker, service.explain_worker):
        monkeypatch.setattr(module, "loop", AsyncMock())
    _quiet(monkeypatch)
    monkeypatch.setattr(service, "_heartbeat", AsyncMock())

    async def run():
        owners.append(current)
        if current == "dashboard":
            await asyncio.Event().wait()

    monkeypatch.setattr(background.financier, "loop", run)
    current = "dashboard"
    async with app.lifespan(app.app):
        await asyncio.sleep(0.05)
    assert all(t.get_name() != "financier" for t in asyncio.all_tasks())
    current = "finance"
    await service.main()
    assert owners == expected


def test_compose_has_same_switches_for_both_processes():
    compose = (Path(__file__).parents[2] / "infra/docker-compose.yml").read_text(encoding="utf8")
    for name in ("dashboard", "finance"):
        block = compose.split(f"\n  {name}:\n", 1)[1].split("\n\n", 1)[0]
        for switch in ('FINANCE_SYNC: "${FINANCE_SYNC:-inproc}"', 'FINANCIER: "${FINANCIER:-off}"',
                       'FINANCIER_BACKLOG: "${FINANCIER_BACKLOG:-off}"',
                       'FINANCIER_ENGINE: "${FINANCIER_ENGINE:-off}"',
                       'FINANCIER_NIGHT_HOUR: "${FINANCIER_NIGHT_HOUR:-3}"'):
            assert switch in block


def test_the_finance_service_starts_without_dashboard_login_settings():
    env = {k: v for k, v in os.environ.items() if k != "TOKEN_SECRET"} | {"PYTHONPATH": os.pathsep.join(sys.path)}
    done = subprocess.run([sys.executable, "-c", "import dashboard.console.finance.service"], env=env,
                          capture_output=True, text=True, timeout=100, check=False)
    assert done.returncode == 0, done.stderr[-500:]


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "flag", "runs"), [
    ("inproc", None, False), ("inproc", "maybe", False), ("inproc", "on", True), ("service", "on", False),
])
async def test_console_reads_bybit_history_only_by_its_flag(monkeypatch, mode, flag, runs):
    monkeypatch.setenv("FINANCE_SYNC", mode)
    monkeypatch.setenv("FINANCIER", "off")
    if flag is None:
        monkeypatch.delenv("FINANCE_BYBIT_LEDGER", raising=False)
    else:
        monkeypatch.setenv("FINANCE_BYBIT_LEDGER", flag)
    started = []

    async def forever(*args):
        started.append("card" if args else "history")
        await asyncio.Event().wait()

    monkeypatch.setattr(app, "init_engine", AsyncMock())
    monkeypatch.setattr(app, "close_engine", AsyncMock())
    _quiet(monkeypatch)
    monkeypatch.setattr(background.bybit_worker, "loop", forever)
    monkeypatch.setattr(background.bybit_worker, "ledger_loop", forever)
    async with app.lifespan(app.app):
        await asyncio.sleep(0.05)
        assert ("history" in started) is runs
        assert ("card" in started) is (mode == "inproc")  # история не занимает место цикла карты
    assert all(t.get_name() != "finance-bybit-ledger" for t in asyncio.all_tasks())


def test_compose_keeps_bybit_history_off_by_default():
    compose = (Path(__file__).parents[2] / "infra/docker-compose.yml").read_text(encoding="utf8")
    block = compose.split("\n  dashboard:\n", 1)[1].split("\n\n", 1)[0]
    assert 'FINANCE_BYBIT_LEDGER: "${FINANCE_BYBIT_LEDGER:-off}"' in block
