"""Atomic route changes and nginx generation confirmation."""
from __future__ import annotations

import importlib
from pathlib import Path

import pytest

INFRA = Path(__file__).resolve().parents[2] / "infra"


@pytest.fixture
def nginx(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(INFRA))
    module = importlib.import_module("rollout_nginx")
    monkeypatch.setattr(module, "STATE", tmp_path)
    module.initialize()
    return module


def test_initialization_never_overwrites_a_recovery_route(nginx):
    path = nginx.STATE / "mcp.servers"
    path.write_text("server 127.0.0.1:49152;\n")
    nginx.initialize()
    assert path.read_text() == "server 127.0.0.1:49152;\n"


def test_invalid_nginx_config_restores_the_route_without_reload(nginx, monkeypatch):
    path = nginx.STATE / "mcp.servers"
    previous = path.read_text()
    calls = []

    def run(*args):
        calls.append(args)
        assert path.read_text() == "server 127.0.0.1:49152;\n"
        raise RuntimeError("invalid nginx config")

    monkeypatch.setattr(nginx, "run", run)
    with pytest.raises(RuntimeError, match="invalid nginx"):
        nginx.switch("mcp", 49152)
    assert path.read_text() == previous
    assert calls == [("nginx", "-t")]


def test_switch_waits_for_new_accepting_workers(nginx, monkeypatch):
    generations = iter([{1}, {1}, {1, 2}, {2}])
    calls = []
    monkeypatch.setattr(nginx, "workers", lambda: next(generations))
    monkeypatch.setattr(nginx, "run", lambda *a: calls.append(a))
    monkeypatch.setattr(nginx.time, "sleep", lambda _: None)
    nginx.switch("mcp", 49152)
    assert calls == [("nginx", "-t"), ("systemctl", "reload", "nginx")]
    assert (nginx.STATE / "mcp.servers").read_text() == "server 127.0.0.1:49152;\n"


def test_unconfirmed_reload_fails_without_losing_recovery_route(nginx, monkeypatch):
    monkeypatch.setattr(nginx, "workers", lambda: {1})
    monkeypatch.setattr(nginx, "run", lambda *a: "")
    with pytest.raises(RuntimeError, match="reload not confirmed"):
        nginx.switch("mcp", 49152, timeout=0)
    assert "49152" in (nginx.STATE / "mcp.servers").read_text()


def test_shutting_down_workers_do_not_accept_new_requests(nginx, monkeypatch):
    monkeypatch.setattr(nginx, "run", lambda *a: "1 nginx: master process\n"
                        "2 nginx: worker process is shutting down\n3 nginx: worker process")
    assert nginx.workers() == {3}


def test_preflight_requires_all_three_installed_routes(nginx, monkeypatch):
    config = "\n".join(f"include {nginx.STATE}/{s}.servers;\n"
                       f"proxy_pass http://{nginx.upstream(s)};" for s in nginx.PORTS)
    monkeypatch.setattr(nginx, "run", lambda *a: config)
    nginx.preflight()
    monkeypatch.setattr(nginx, "run", lambda *a: config.replace("proxy_pass http://vera3_mcp;", ""))
    with pytest.raises(RuntimeError, match="route not installed"):
        nginx.preflight()
