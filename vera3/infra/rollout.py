"""Sequential replacement with a ready HTTP bridge before stopping each public service."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from rollout_nginx import PORTS, preflight, run, switch

LABEL = "vera3.rollout.service"
BRIDGE_COMMANDS = {
    # Saved images may predate the bridge flag, but use these same entry points.
    "mcp": "import contextlib, runpy; import vera_mcp.server as s; "
           "s.delivery_running = s.cloud_pickup_running = s.review_running = "
           "contextlib.nullcontext; runpy.run_module('vera_mcp', run_name='__main__')",
    "mcp-hub": "import functools, runpy; import vera_hub.app as a; "
               "a.build_app = functools.partial(a.build_app, background=False); "
               "runpy.run_module('vera_hub', run_name='__main__')",
}


def compose(*args: str) -> str:
    return run("docker", "compose", *args)


def check_installation() -> list[str]:
    services = compose("config", "--services").splitlines()
    if any(service in PORTS for service in services):
        preflight()
    return services


def changed(service: str) -> bool:
    ids = run("docker", "ps", "-aq", "--filter",
              "label=com.docker.compose.project=vera3", "--filter",
              f"label=com.docker.compose.service={service}", "--filter",
              "label=com.docker.compose.oneoff=False").splitlines()
    if not ids:
        return True
    expected = run("docker", "image", "inspect", "-f", "{{.Id}}", f"vera3-{service}")
    config_hash = compose("config", "--hash", service).split()[-1]
    for container in ids:
        actual = run("docker", "inspect", "-f", '{{.Image}} '
                     '{{index .Config.Labels "com.docker.compose.config-hash"}} '
                     '{{.State.Running}}', container).split()
        if actual != [expected, config_hash, "true"]:
            return True
    return False


def ready(service: str, port: int, timeout: float = 90) -> None:
    path = "/console/" if service == "dashboard" else "/healthz"
    accepted = {200, 302, 303, 401} if service == "dashboard" else {200}
    deadline = time.monotonic() + timeout
    # Do not follow a login redirect outside the listener being checked.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args: object, **kwargs: object) -> None:
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    while True:
        try:
            with opener.open(f"http://127.0.0.1:{port}{path}", timeout=2) as response:
                if response.status in accepted:
                    return
        except urllib.error.HTTPError as error:
            if error.code in accepted:
                return
        except (OSError, TimeoutError):
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError(f"{service} did not become ready in {timeout}s")
        time.sleep(0.5)


def remove_bridge(container: str) -> None:
    run("docker", "stop", "--time", "40", container)
    run("docker", "rm", container)


def bridges(service: str) -> list[str]:
    return run("docker", "ps", "-aq", "--filter",
               f"label={LABEL}={service}", "--filter",
               "label=com.docker.compose.project=vera3").splitlines()


def replace(service: str) -> None:
    name = f"vera3-rollout-{service}-{uuid.uuid4().hex[:12]}"
    args = ["run", "-d", "--no-deps", "--pull", "never", "--name", name,
            "--label", f"{LABEL}={service}", "-p", "127.0.0.1::8000",
            "-e", "VERA_ROLLOUT_BRIDGE=1"]
    if service == "dashboard":
        args += ["-e", "PULT_LOOPS=service"]
    if service in BRIDGE_COMMANDS:
        args += ["--entrypoint", "python"]
    # Keep a failed/uncertain launch for inspection; it has never received traffic.
    command = ["-c", BRIDGE_COMMANDS[service]] if service in BRIDGE_COMMANDS else []
    compose(*args, service, *command)
    try:
        published = run("docker", "port", name, "8000/tcp")
        if not published.startswith("127.0.0.1:") or "\n" in published:
            raise RuntimeError(f"unexpected bridge listener: {service}")
        port = int(published.rsplit(":", 1)[1])
        ready(service, port)
    except (RuntimeError, ValueError, subprocess.TimeoutExpired):
        remove_bridge(name)
        raise
    # Once a switch is attempted its outcome may be uncertain. Never remove the
    # bridge on failure: a later rollback/retry switches away before cleaning it.
    switch(service, port)
    compose("up", "-d", "--no-deps", "--no-build", service)
    ready(service, PORTS[service])
    switch(service, PORTS[service])
    for container in bridges(service):
        remove_bridge(container)


def rollout() -> None:
    services = check_installation()
    for service in PORTS:
        if service in services and changed(service):
            print(f"rolling {service}", flush=True)
            replace(service)
        elif service in services and bridges(service):
            ready(service, PORTS[service])
            switch(service, PORTS[service])
            for container in bridges(service):
                remove_bridge(container)
    for service in services:
        if service not in PORTS:
            compose("up", "-d", "--no-deps", "--no-build", service)


if __name__ == "__main__":
    try:
        target = Path(os.environ.get("TARGET_DIR", Path(__file__).resolve().parents[1]))
        os.chdir(target / "infra")
        if sys.argv[1:] == ["--check"]:
            check_installation()
        elif sys.argv[1:]:
            raise RuntimeError("usage: rollout.py [--check]")
        else:
            rollout()
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"rollout failed: {exc}", flush=True)
        raise SystemExit(1) from None
