"""Exercise the release ordering and failures without Docker or repository writes."""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

INFRA = Path(__file__).resolve().parents[2] / "infra"


@pytest.fixture
def rollout(monkeypatch):
    monkeypatch.syspath_prepend(str(INFRA))
    return importlib.import_module("rollout")


@pytest.fixture
def harness(rollout, monkeypatch):
    calls = []

    def compose(*args):
        calls.append(("compose", *args))
        return ""

    def run(*args):
        calls.append(args)
        if args[:2] == ("docker", "port"):
            return "127.0.0.1:49152"
        return ""

    monkeypatch.setattr(rollout, "compose", compose)
    monkeypatch.setattr(rollout, "run", run)
    monkeypatch.setattr(rollout, "ready", lambda *a: calls.append(("ready", *a)))
    monkeypatch.setattr(rollout, "switch", lambda *a: calls.append(("switch", *a)))
    monkeypatch.setattr(rollout, "bridges", lambda _: ["bridge"])
    return calls


@pytest.mark.parametrize("service", ["mcp", "mcp-hub", "dashboard"])
def test_ready_bridge_precedes_replacement_and_is_drained_last(rollout, harness, service):
    rollout.replace(service)
    events = [call for call in harness if call[0] in {"ready", "switch"}
              or call[:2] in {("compose", "up"), ("docker", "stop"), ("docker", "rm")}]
    assert events == [
        ("ready", service, 49152), ("switch", service, 49152),
        ("compose", "up", "-d", "--no-deps", "--no-build", service),
        ("ready", service, rollout.PORTS[service]),
        ("switch", service, rollout.PORTS[service]),
        ("docker", "stop", "--time", "40", "bridge"), ("docker", "rm", "bridge"),
    ]
    launch = harness[0]
    assert "127.0.0.1::8000" in launch
    assert "VERA_ROLLOUT_BRIDGE=1" in launch
    assert ("PULT_LOOPS=service" in launch) == (service == "dashboard")
    assert "--remove-orphans" not in launch


def test_unready_candidate_leaves_old_service_and_routing_untouched(rollout, harness, monkeypatch):
    def fail(*args):
        raise RuntimeError("not ready")

    monkeypatch.setattr(rollout, "ready", fail)
    with pytest.raises(RuntimeError, match="not ready"):
        rollout.replace("mcp")
    assert not [call for call in harness if call[0] == "switch" or call[:2] == ("compose", "up")]
    assert any(call[:2] == ("docker", "stop") for call in harness)


@pytest.mark.parametrize("failure", ["switch", "canonical"])
def test_failure_after_switch_attempt_retains_the_bridge(rollout, harness, monkeypatch, failure):
    def fail(*args):
        if failure == "switch" or args[1] == 8007:
            raise RuntimeError("uncertain")

    monkeypatch.setattr(rollout, "switch" if failure == "switch" else "ready", fail)
    with pytest.raises(RuntimeError, match="uncertain"):
        rollout.replace("mcp")
    assert not [call for call in harness if call[:2] in {("docker", "rm"), ("docker", "stop")}]


def test_only_changed_public_services_are_replaced_serially(rollout, monkeypatch):
    calls = []
    monkeypatch.setattr(rollout, "preflight", lambda: None)
    monkeypatch.setattr(rollout, "changed", lambda s: s != "mcp-hub")
    monkeypatch.setattr(rollout, "bridges", lambda s: [])
    monkeypatch.setattr(rollout, "replace", lambda s: calls.append(s))

    def compose(*args):
        if args == ("config", "--services"):
            return "postgres\nmcp\nmcp-hub\ndashboard\ngateway"
        calls.append(args)
        return ""

    monkeypatch.setattr(rollout, "compose", compose)
    rollout.rollout()
    assert calls == ["mcp", "dashboard",
                     ("up", "-d", "--no-deps", "--no-build", "postgres"),
                     ("up", "-d", "--no-deps", "--no-build", "gateway")]


def test_non_public_stack_does_not_require_nginx(rollout, monkeypatch):
    monkeypatch.setattr(rollout, "compose", lambda *a: "gateway\nworker")
    monkeypatch.setattr(rollout, "preflight", lambda: pytest.fail("unexpected nginx dependency"))
    assert rollout.check_installation() == ["gateway", "worker"]


def test_cli_checks_the_target_compose_directory(tmp_path):
    target = tmp_path / "target"
    (target / "infra").mkdir(parents=True)
    binary = tmp_path / "bin"
    binary.mkdir()
    docker = binary / "docker"
    docker.write_text('#!/bin/sh\npwd > "$ROLLOUT_CWD"\nprintf "gateway\\nworker\\n"\n')
    docker.chmod(0o755)
    cwd_log = tmp_path / "cwd"
    done = subprocess.run(
        [sys.executable, str(INFRA / "rollout.py"), "--check"],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "TARGET_DIR": str(target), "ROLLOUT_CWD": str(cwd_log),
             "PATH": str(binary) + os.pathsep + os.environ["PATH"]},
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert cwd_log.read_text().strip() == str(target / "infra")


@pytest.mark.parametrize(("actual", "changed"), [
    ("image hash true", False), ("old hash true", True),
    ("image old true", True), ("image hash false", True),
])
def test_change_detection_includes_image_configuration_and_running_state(
    rollout, monkeypatch, actual, changed,
):
    monkeypatch.setattr(rollout, "compose", lambda *a: "container" if a[0] == "ps" else "mcp hash")
    def run(*args):
        if args[1] == "ps":
            return "container"
        return "image" if args[1] == "image" else actual

    monkeypatch.setattr(rollout, "run", run)
    assert rollout.changed("mcp") is changed


@pytest.mark.parametrize(("service", "status", "accepted"), [
    ("mcp", 200, True), ("mcp", 503, False), ("mcp-hub", 401, False),
    ("dashboard", 303, True), ("dashboard", 500, False),
])
def test_readiness_uses_real_http_and_never_follows_redirects(rollout, service, status, accepted):
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(status)
            self.send_header("Location", "http://127.0.0.1:1/should-not-be-followed")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        if accepted:
            rollout.ready(service, server.server_port, timeout=0)
        else:
            with pytest.raises(RuntimeError, match="did not become ready"):
                rollout.ready(service, server.server_port, timeout=0)
        assert paths == ["/console/" if service == "dashboard" else "/healthz"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
