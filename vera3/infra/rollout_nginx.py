"""Switch an upstream and wait until the old nginx generation stops accepting."""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

PORTS = {"mcp": 8007, "mcp-hub": 8008, "dashboard": 8003}
STATE = Path("/var/lib/vera3-rollout")


def run(*args: str) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=120)
    if result.returncode:
        # Compose diagnostics may contain environment values, so keep them private.
        raise RuntimeError(f"{args[0]} {args[1]} failed (exit {result.returncode})")
    return result.stdout.strip()


def upstream(service: str) -> str:
    return "vera3_" + service.replace("-", "_")


def initialize() -> None:
    STATE.mkdir(mode=0o755, parents=True, exist_ok=True)
    for service, port in PORTS.items():
        path = STATE / f"{service}.servers"
        if not path.exists():
            path.write_text(f"server 127.0.0.1:{port};\n")


def preflight() -> None:
    config = run("nginx", "-T")
    for service in PORTS:
        path = STATE / f"{service}.servers"
        if not path.is_file() or f"include {path};" not in config:
            raise RuntimeError(f"nginx upstream not installed: {path}")
        if not re.search(rf"proxy_pass\s+http://{upstream(service)}[;/]", config):
            raise RuntimeError(f"nginx route not installed: {service}")


def workers() -> set[int]:
    rows = run("ps", "-C", "nginx", "-o", "pid=,args=")
    return {int(row.split()[0]) for row in rows.splitlines()
            if "nginx: worker process" in row and "shutting down" not in row}


def switch(service: str, port: int, timeout: float = 10) -> None:
    path = STATE / f"{service}.servers"
    previous = path.read_text()
    staged = path.with_suffix(".pending")
    staged.write_text(f"server 127.0.0.1:{port};\n")
    os.replace(staged, path)
    try:
        run("nginx", "-t")
    except (RuntimeError, subprocess.TimeoutExpired):
        staged.write_text(previous)
        os.replace(staged, path)
        raise
    old = workers()
    if not old:
        raise RuntimeError("nginx has no workers; refusing to stop an upstream")
    run("systemctl", "reload", "nginx")
    deadline = time.monotonic() + timeout
    while True:
        accepting = workers()
        if accepting - old and not old & accepting:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("nginx reload not confirmed; both copies retained")
        time.sleep(0.2)


if __name__ == "__main__":
    initialize()
