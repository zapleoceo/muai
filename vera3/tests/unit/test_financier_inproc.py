"""Exactly one process owns F8 when enabled. Neither process starts it by default."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from dashboard import app
from dashboard.console.finance import service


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
    for module in (app.office_pm, app.inbox_worker, app.finance_inbox, app.bybit_worker, app.mono_sync, app.fx_worker,
                   service.explain_worker):
        monkeypatch.setattr(module, "loop", AsyncMock())
    monkeypatch.setattr(service, "_heartbeat", AsyncMock())
    refuse = AsyncMock()
    monkeypatch.setattr(service, "_refuse", refuse)
    monkeypatch.setattr(app, "start_watchdog", lambda: None)
    monkeypatch.setattr(app, "stop_watchdog", AsyncMock())
    monkeypatch.setattr(app, "start_scheduler", lambda: None)

    async def run():
        owners.append(current)
        if current == "dashboard":
            await asyncio.Event().wait()

    monkeypatch.setattr(app.financier, "loop", run)
    current = "dashboard"
    async with app.lifespan(app.app):
        await asyncio.sleep(0)
    assert all(t.get_name() != "financier" for t in asyncio.all_tasks())
    current = "finance"
    await service.main()
    assert owners == expected
    assert refuse.await_count == (mode == "inproc")


def test_compose_has_same_switches_for_both_processes():
    compose = (Path(__file__).parents[2] / "infra/docker-compose.yml").read_text(encoding="utf8")
    for name in ("dashboard", "finance"):
        block = compose.split(f"\n  {name}:\n", 1)[1].split("\n\n", 1)[0]
        for switch in ('FINANCE_SYNC: "${FINANCE_SYNC:-inproc}"', 'FINANCIER: "${FINANCIER:-off}"',
                       'FINANCIER_BACKLOG: "${FINANCIER_BACKLOG:-off}"',
                       'FINANCIER_ENGINE: "${FINANCIER_ENGINE:-off}"',
                       'FINANCIER_NIGHT_HOUR: "${FINANCIER_NIGHT_HOUR:-3}"'):
            assert switch in block


def test_compose_gives_the_service_the_sources_and_the_room_of_the_console():
    """Financier moves to the service with the loops and reads the same personal sources and owner answers."""
    services = yaml.safe_load((Path(__file__).parents[2] / "infra/docker-compose.yml").read_text(encoding="utf8"))["services"]
    for name in ("VERA_FINANCE_SOURCES", "OFFICE_ROOM", "VERANDA_PAYMENT_MAILBOX", "BROKER_URL", "BROKER_PROJECT_KEY"):
        assert services["finance"]["environment"][name] == services["dashboard"]["environment"][name], name
    assert services["finance"]["profiles"] == ["finance"]


def test_the_finance_service_starts_without_dashboard_login_settings():
    env = {k: v for k, v in os.environ.items() if k != "TOKEN_SECRET"} | {"PYTHONPATH": os.pathsep.join(sys.path)}
    done = subprocess.run([sys.executable, "-c", "import dashboard.console.finance.service"], env=env,
                          capture_output=True, text=True, timeout=100, check=False)
    assert done.returncode == 0, done.stderr[-500:]
