"""No process runs a loop of F8: the passes belong to the engine role. Both processes get the same switches."""

import asyncio
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from dashboard import app, background, loops_owner, watchdog_loop
from dashboard.console.department import roles
from dashboard.console.finance import service
from dashboard.console.financier import engine_role


@asynccontextmanager
async def _owned():
    yield asyncio.Event()


def _quiet(monkeypatch):
    """Замок всегда наш, чужие циклы ничего не делают."""
    monkeypatch.setattr(loops_owner, "ownership", _owned)
    for module in (background.inbox_worker, background.finance_inbox, background.mono_sync,
                   background.fx_worker, background.poster_sync, background.scheduler, background.prompt_nightly):
        monkeypatch.setattr(module, "loop", AsyncMock())
    monkeypatch.setattr(watchdog_loop, "watchdog_loop", AsyncMock())
    monkeypatch.setattr(background.office_telemetry, "office_telemetry_loop", AsyncMock())


@pytest.mark.parametrize("mode", ["inproc", "service"])
def test_no_process_starts_a_financier_loop(monkeypatch, mode):
    """Проходы зовёт роль движка (`engine_role.intake`), своего цикла у Финансиста нет ни в одном процессе."""
    monkeypatch.setenv("FINANCE_SYNC", mode)
    monkeypatch.setenv("FINANCIER", "on")
    assert all("financier" not in spec.name for spec in background.specs(asyncio.Event()))
    assert roles.ROLES["finance"] is engine_role.ROLE and engine_role.ROLE.intake is engine_role.intake
    assert not hasattr(service, "financier") and not hasattr(background, "financier")


def test_compose_gives_the_financier_switches_to_the_console_only():
    compose = (Path(__file__).parents[2] / "infra/docker-compose.yml").read_text(encoding="utf8")
    blocks = {name: compose.split(f"\n  {name}:\n", 1)[1].split("\n\n", 1)[0] for name in ("dashboard", "finance")}
    for switch in ('FINANCIER: "${FINANCIER:-on}"', 'FINANCIER_BACKLOG: "${FINANCIER_BACKLOG:-on}"',
                   'FINANCIER_NIGHT_HOUR: "${FINANCIER_NIGHT_HOUR:-3}"'):
        assert switch in blocks["dashboard"] and switch not in blocks["finance"]
    assert all('FINANCE_SYNC: "${FINANCE_SYNC:-inproc}"' in block for block in blocks.values())
    assert "FINANCIER_ENGINE" not in compose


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
    monkeypatch.setenv("FINANCE_BYBIT_FUNDING_PAY", "off")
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


@pytest.mark.parametrize(("ledger", "funding", "tasks"), [
    (None, None, 1), (None, "off", 0), ("on", None, 1), ("on", "on", 1), ("off", "on", 1), ("off", "off", 0),
])
def test_one_history_task_for_funding_pay_and_the_ledger(monkeypatch, ledger, funding, tasks):
    for name, value in (("FINANCE_BYBIT_LEDGER", ledger), ("FINANCE_BYBIT_FUNDING_PAY", funding)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("FINANCE_SYNC", "inproc")
    monkeypatch.setenv("FINANCIER", "off")
    found = [s for s in background.specs(asyncio.Event()) if s.name == "finance-bybit-ledger"]
    assert len(found) == tasks


def test_compose_passes_funding_pay_on_by_default():
    compose = (Path(__file__).parents[2] / "infra/docker-compose.yml").read_text(encoding="utf8")
    block = compose.split("\n  dashboard:\n", 1)[1].split("\n\n", 1)[0]
    assert 'FINANCE_BYBIT_FUNDING_PAY: "${FINANCE_BYBIT_FUNDING_PAY:-on}"' in block


def test_compose_keeps_bybit_history_off_by_default():
    compose = (Path(__file__).parents[2] / "infra/docker-compose.yml").read_text(encoding="utf8")
    block = compose.split("\n  dashboard:\n", 1)[1].split("\n\n", 1)[0]
    assert 'FINANCE_BYBIT_LEDGER: "${FINANCE_BYBIT_LEDGER:-off}"' in block
