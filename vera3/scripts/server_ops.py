#!/usr/bin/env python3
"""Служба хоста для коннектора хаба `vera/server` (docs/server-hub.md): закрытый список действий.

Слушает unix-сокет, одна строка JSON на запрос и одна на ответ. Работает от root, потому что ей нужен
docker, поэтому принимает только имена из списков ниже: ни команд, ни путей снаружи. Базы данных не
перезапускает, ничего не удаляет, .env не читает. Только стандартная библиотека: ставится на хост
(scripts/install_server_ops.sh), а не в контейнер.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

STATE = Path(os.environ.get("SERVER_OPS_DIR", "/var/lib/vera3-ops"))
HUB_UID = 10001  # пользователь контейнера vera3-mcp-hub: сокет открыт только ему
CHECKOUT = Path("/var/www/muai-checkout")
ROLLBACK = str(CHECKOUT / "vera3/scripts/rollback_release.sh")
DEPLOY_BUSY = 15  # код rollback_release.sh «идёт выкладка»

#: Проект → контейнеры, у которых читают журнал и которые перезапускают. Баз, Redis и pgbouncer здесь нет.
SERVICES: dict[str, tuple[str, ...]] = {
    "muai": ("vera3-mcp", "vera3-mcp-hub", "vera3-dashboard", "vera3-dashboard-reader", "vera3-pult-worker",
             "vera3-dispatcher", "vera3-gateway", "vera3-brain-search", "vera3-brain-triage-1",
             "vera3-brain-triage-2", "vera3-bot-telegram", "vera3-media-worker", "vera3-ingestor-gmail",
             "vera3-ingestor-telegram", "vera3-ingestor-slack", "vera3-ingestor-zalo",
             "vera3-ingestor-whatsapp", "vera3-torrent-search-1"),
    "aibroker": ("aibroker-api", "aibroker-monitor", "aibroker-agent-worker", "aibroker-agent-worker-codex",
                 "aibroker-agent-worker-claude2", "aibroker-agent-opencode", "aibroker-agent-git"),
    "sniffer": ("sniffer-worker", "sniffer-dashboard", "sniffer-notifier", "sniffer-bot",
                "sniffer-agent-collector", "sniffer-collector"),
    "sim": ("sim-api", "sim-worker", "sim-telegram", "sim-evolution"),
    "academy": ("academy-api",),
}
PROJECT_OF = {name: project for project, names in SERVICES.items() for name in names}
#: Тот же замок, что берёт выкладка проекта: перезапуск встаёт с ней в одну очередь.
LOCKS = {"muai": "/var/lock/vera3-deploy.lock", "sniffer": "/var/lock/sniffer-deploy.lock",
         "aibroker": "/var/www/aibroker/.git/aibroker-deploy.lock"}
DB = ("docker", "exec", "vera3-postgres", "psql", "-U", "vera_office_ro", "-d", "vera", "-X", "-At",
      "-v", "ON_ERROR_STOP=1", "-c")
MAX_ROWS = 200
_COMMIT = re.compile(r"[0-9a-f]{7,40}")


class Refused(ValueError):
    """Запрос вне закрытого списка."""


def run(argv: list[str], timeout: float = 25) -> tuple[int, str]:
    done = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                          timeout=timeout, check=False)
    return done.returncode, done.stdout.decode("utf-8", "replace")


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _head(folder: str) -> str:
    code, out = run(["git", "-c", f"safe.directory={folder}", "-C", folder, "rev-parse", "HEAD"])
    return out.strip() if code == 0 else ""


def versions() -> dict[str, str]:
    refs = CHECKOUT / ".git/refs/vera3"
    code, image = run(["docker", "inspect", "academy-api", "--format", "{{.Config.Image}}"])
    return {"muai": _read(refs / "deployed"), "muai_previous": _read(refs / "previous"),
            "aibroker": _head("/var/www/aibroker"), "sniffer": _head("/var/www/sniffer"),
            "sim": _read(Path("/var/www/sim/REVISION")), "academy": image.strip() if code == 0 else ""}


def status(_: dict[str, Any]) -> dict[str, Any]:
    _code, out = run(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Status}}"])
    disk = shutil.disk_usage("/")
    memory = {key: int(value.split()[0]) // 1024 for key, _, value in
              (line.partition(":") for line in Path("/proc/meminfo").read_text().splitlines())
              if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree")}
    return {"versions": versions(), "containers": dict(sorted(
                line.split("\t", 1) for line in out.splitlines() if "\t" in line)),
            "disk_gb": {"total": disk.total >> 30, "free": disk.free >> 30},
            "memory_mb": memory, "load": list(os.getloadavg())}


def service(args: dict[str, Any]) -> str:
    name = args.get("service")
    if not isinstance(name, str) or name not in PROJECT_OF:
        raise Refused("unknown service; allowed: " + ", ".join(PROJECT_OF))
    return name


def logs(args: dict[str, Any]) -> dict[str, Any]:
    name, lines = service(args), args.get("lines", 100)
    if type(lines) is not int or not 1 <= lines <= 1000:
        raise Refused("lines: 1..1000")
    code, out = run(["docker", "logs", "--timestamps", "--tail", str(lines), name])
    return {"service": name, "ok": code == 0, "text": out[-100_000:]}


def database(args: dict[str, Any]) -> dict[str, Any]:
    """SELECT под ролью, которой открыты только представления схемы office_ro."""
    sql = args.get("sql")
    if not isinstance(sql, str) or not sql.strip() or "\0" in sql:
        raise Refused("sql: one SELECT over the office_ro views")
    # Начало с SELECT важно: строку с обратной косой черты psql принял бы за свою команду.
    wrapped = (f"SELECT coalesce(json_agg(t), '[]') FROM (SELECT * FROM ({sql.strip().rstrip(';')}\n) q "
               f"LIMIT {MAX_ROWS}) t")
    code, out = run([*DB, wrapped])
    if code:
        return {"ok": False, "error": out.strip()[-2000:]}
    return {"ok": True, "rows": json.loads(out), "max_rows": MAX_ROWS}


class Queue:
    """Действия идут по одному; итог каждого остаётся в jobs.jsonl вместе с именем вызвавшего."""

    def __init__(self, folder: Path) -> None:
        self._file = folder / "jobs.jsonl"
        self._guard, self._turn = threading.Lock(), threading.Lock()
        self.jobs: deque[dict[str, Any]] = deque(maxlen=50)
        known: dict[str, dict[str, Any]] = {}
        for line in _read(self._file).splitlines():
            job = json.loads(line)
            known[job["id"]] = job
        self.jobs.extend(known.values())
        for job in self.jobs:
            if job["state"] in ("queued", "running"):
                job["state"] = "interrupted"

    def _save(self, job: dict[str, Any], **changes: Any) -> None:
        with self._guard:
            job.update(changes)
            with self._file.open("a") as file:
                file.write(json.dumps(job, ensure_ascii=False) + "\n")
        print(f"{job['id']} {job['action']} {job['target']} by {job['caller']}: {job['state']}", flush=True)

    def start(self, action: str, target: str, caller: str, work: Any) -> dict[str, Any]:
        job = {"id": f"{time.time_ns() // 1_000_000}", "action": action, "target": target, "caller": caller,
               "state": "queued", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        self.jobs.append(job)
        self._save(job)
        thread = threading.Thread(target=self._run, args=(job, work))
        thread.start()
        thread.join(20)  # короткое действие успевает к ответу, долгое дочитывают через jobs
        return dict(job)

    def _run(self, job: dict[str, Any], work: Any) -> None:
        with self._turn:
            self._save(job, state="running")
            try:
                ok, text = work()
            except Exception as exc:  # итог должен остаться в журнале, иначе работа числилась бы идущей
                ok, text = False, f"{type(exc).__name__}: {exc}"
            self._save(job, state="done" if ok else "failed", output=text[-4000:])


def health(name: str) -> str:
    code, out = run(["docker", "inspect", name, "--format",
                     "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}"])
    return out.strip() if code == 0 else "missing"


def restart_now(name: str, wait_s: float = 120) -> tuple[bool, str]:
    lock = LOCKS.get(PROJECT_OF[name])
    with open(lock or os.devnull, "a") as held:
        if lock:
            fcntl.flock(held, fcntl.LOCK_EX)  # ждёт конца выкладки
        code, out = run(["docker", "restart", name], timeout=120)
    if code:
        return False, out
    deadline = time.monotonic() + wait_s
    while (state := health(name)) == "starting" and time.monotonic() < deadline:
        time.sleep(2)
    return state in ("healthy", "running"), f"{name}: {state}"


def rollback_now(target: str) -> tuple[bool, str]:
    """Скрипт сам берёт замок, проверяет здоровье и пишет причину отказа."""
    while True:
        code, out = run(["bash", ROLLBACK, *([target] if target else [])], timeout=3000)
        if code != DEPLOY_BUSY:
            return code == 0, f"exit {code}\n{out}"
        time.sleep(10)


class Ops:
    def __init__(self, folder: Path = STATE) -> None:
        self.queue = Queue(folder)

    def restart(self, args: dict[str, Any], caller: str) -> dict[str, Any]:
        name = service(args)
        if args.get("dry_run"):
            return {"dry_run": True, "would_restart": name, "now": health(name),
                    "waits_for_deploy": PROJECT_OF[name] in LOCKS}
        return self.queue.start("restart", name, caller, lambda: restart_now(name))

    def rollback(self, args: dict[str, Any], caller: str) -> dict[str, Any]:
        target = args.get("commit") or ""
        if not isinstance(target, str) or (target and not _COMMIT.fullmatch(target)):
            raise Refused("commit: 7-40 hex characters")
        if args.get("dry_run"):
            code, out = run(["bash", ROLLBACK, "--list"], timeout=60)
            known = versions()
            return {"dry_run": True, "ok": code == 0, "deployed": known["muai"],
                    "would_return_to": target or known["muai_previous"], "saved": out.split()}
        return self.queue.start("rollback", target or "previous", caller, lambda: rollback_now(target))

    def answer(self, request: Any) -> dict[str, Any]:
        if not isinstance(request, dict) or not isinstance(args := request.get("args") or {}, dict):
            raise Refused("bad request")
        action, caller = request.get("action"), str(request.get("caller") or "unknown")[:32]
        reads = {"status": status, "logs": logs, "db": database,
                 "jobs": lambda _: {"jobs": [dict(job) for job in self.queue.jobs][-20:]}}
        if action in reads:
            return reads[action](args)
        if action == "restart":
            return self.restart(args, caller)
        if action == "rollback":
            return self.rollback(args, caller)
        raise Refused("unknown action")


class Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            reply = {"result": self.server.ops.answer(json.loads(self.rfile.readline(200_000)))}
        except (Refused, json.JSONDecodeError) as exc:
            reply = {"error": str(exc)}
        except subprocess.TimeoutExpired:
            reply = {"error": "the server did not answer in time"}
        except OSError as exc:
            reply = {"error": type(exc).__name__}
        self.wfile.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")


def main() -> None:
    path = STATE / "ops.sock"
    path.unlink(missing_ok=True)
    with socketserver.ThreadingUnixStreamServer(str(path), Handler) as server:
        os.chown(path, HUB_UID, 0)  # the group of the container user is another number
        path.chmod(0o660)
        server.daemon_threads = True
        server.ops = Ops()
        print("listening", path, flush=True)
        server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
