"""Запуск службы диспетчера: по умолчанию выключена, без настроек не стартует."""
import ast
import json
import logging
import subprocess  # noqa: S404
import sys
from pathlib import Path

import pytest
from server_dispatcher import bootstrap, live, service
from vera_shared.inbox.runtime_delivery import run_one
from vera_shared.inbox.runtime_rapid.rapid import process_event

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


async def test_configured_dispatcher_starts_shared_runtime_and_closes_the_engine(monkeypatch):
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    for name in service.REQUIRED:
        monkeypatch.setenv(name, "http://example.invalid" if name.endswith("URL") else "fixture")
    events = []

    async def init():
        events.append("connect")

    async def close():
        events.append("close")

    async def run(ports, stop, heartbeat, *, runtime):
        assert runtime.process_event is process_event
        assert runtime.deliver_one.func is run_one
        assert runtime.deliver_one.keywords == {"server_dispatcher": True}
        assert ports.queue is not None and not stop.is_set()
        assert heartbeat == service.HEARTBEAT
        events.append("run")
        raise RuntimeError("fixture stops the worker")

    monkeypatch.setattr(service, "init_engine", init)
    monkeypatch.setattr(service, "close_engine", close)
    monkeypatch.setattr(live, "run_live", run)
    with pytest.raises(RuntimeError, match="fixture stops the worker"):
        await service.main(bootstrap.build_runtime)
    assert events == ["connect", "run", "close"]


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


async def test_dispatcher_bootstrap_loads_live_runtime_without_dashboard():
    root = Path(__file__).resolve().parents[2]
    script = """
import sys
from importlib.abc import MetaPathFinder
from pathlib import Path
from runpy import run_module

class DispatcherImage(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition(".")[0] == "dashboard":
            raise AssertionError(f"Dashboard import from Dispatcher: {fullname}")

root = Path(sys.argv[1])
dispatcher = root / "services" / "dispatcher"
sys.path[:0] = [str(root / "shared"), str(dispatcher / "src")]
sys.meta_path.insert(0, DispatcherImage())
runtime = run_module("server_dispatcher.bootstrap")["build_runtime"]()
assert callable(runtime.process_event)
assert callable(runtime.deliver_one)
"""
    subprocess.run([sys.executable, "-I", "-c", script, str(root)], check=True, timeout=30)  # noqa: S603
