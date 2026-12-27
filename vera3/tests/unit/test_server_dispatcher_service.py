"""Запуск службы диспетчера: по умолчанию выключена, без настроек не стартует."""
import ast
import json
import logging
from pathlib import Path

import pytest
from server_dispatcher import service

pytestmark = pytest.mark.asyncio


async def test_service_off_by_default_stays_idle(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.delenv("DISPATCHER_MODE", raising=False)
    beats = []

    async def no_db(*_a, **_k):
        raise AssertionError("off must not touch the database")

    async def beat():
        beats.append(1)

    monkeypatch.setattr(service, "init_engine", no_db)
    monkeypatch.setattr(service, "_heartbeat", beat)
    await service.main(lambda: pytest.fail("off must not assemble the inbox runtime"))
    assert beats == [1] and "DISPATCHER_MODE=off" in caplog.text


async def test_live_without_config_stays_idle(monkeypatch, caplog):
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    for name in service.REQUIRED:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BROKER_PROJECT_KEY", "secret-broker-key")  # есть ключ, но нет BROKER_URL

    async def no_db(*_a, **_k):
        raise AssertionError("unconfigured service must not start")

    async def beat():
        return None

    monkeypatch.setattr(service, "init_engine", no_db)
    monkeypatch.setattr(service, "_heartbeat", beat)
    await service.main(lambda: pytest.fail("unconfigured service must not assemble the inbox runtime"))
    assert "BROKER_URL" in caplog.text and "secret-broker-key" not in caplog.text


async def test_build_ports_reads_queue_name(monkeypatch):
    for name in service.REQUIRED:
        monkeypatch.setenv(name, "http://x" if name.endswith("URL") else "k")
    monkeypatch.setenv("DISPATCHER_QUEUE", "chat-fast")
    ports = service.build_ports(None, None)
    assert ports.queue.queue == "chat-fast"
    monkeypatch.delenv("DISPATCHER_QUEUE")
    assert service.build_ports(None, None).queue.queue == "agent.office"
    assert json.dumps(service.missing_config()) == "[]"


async def test_dispatcher_and_dashboard_packages_do_not_import_each_other():
    services = Path(__file__).resolve().parents[2] / "services"
    for package, forbidden in (("dispatcher", "dashboard"), ("dashboard", "server_dispatcher")):
        for path in (services / package / "src").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    modules = [node.module or ""]
                elif (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
                      and isinstance(node.args[0].value, str)
                      and (getattr(node.func, "id", None) in {"import_module", "__import__"}
                           or getattr(node.func, "attr", None) == "import_module")):
                    modules = [node.args[0].value]
                else:
                    continue
                assert all(module.partition(".")[0] != forbidden for module in modules), (path, node.lineno, modules)
