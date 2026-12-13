"""Минимальный клиент исполнителя Офиса v2 для машины с сессиями Claude (E1, тень).

Регистрирует машину исполнителем и держит её живой: room_instance_hello → office_hello →
цикл office_wait (ответы на пробы живости) → office_state offline при выходе. Задач не
берёт и сессии не трогает: в E1 office_wait несёт только пробы. Только стандартная
библиотека Python 3.12; токен — ROOM_MCP_TOKEN из окружения или ~/.vera/room.env, handle
экземпляра — в ~/.vera/office_executor.json (оба вне репозитория, не печатаются).

    python vera3/scripts/office_executor_client.py once --projects Vera,SIM
    python vera3/scripts/office_executor_client.py run --projects Vera,SIM --interval 60
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from room_env import load_env, require
from room_mcp_client import ToolError, call_tool

DEFAULT_MCP_URL = "https://dima.veranda.my/mcp"
STATE_FILE = Path.home() / ".vera" / "office_executor.json"
RUNTIME = "claude-code"
Call = Callable[[str, dict[str, Any]], dict[str, Any]]


class Client:
    def __init__(self, call: Call, *, projects: list[str], machine: str,
                 max_parallel: int, state: Path = STATE_FILE) -> None:
        self._call, self._state = call, state
        self._claim = {"runtime": RUNTIME, "machine": machine,
                       "projects_available": projects, "max_parallel": max_parallel}
        self.instance: str | None = None

    def _saved(self) -> str | None:
        try:
            return json.loads(self._state.read_text(encoding="utf-8")).get("instance")
        except (OSError, ValueError):
            return None

    def _save(self, instance: str) -> None:
        self._state.parent.mkdir(parents=True, exist_ok=True)
        self._state.write_text(json.dumps({"instance": instance}), encoding="utf-8")
        if os.name == "posix":
            self._state.chmod(0o600)

    def enroll(self) -> dict[str, Any]:
        """resume прежнего handle; протухший (чужой или после сброса) — новый экземпляр."""
        label = f"office-executor@{self._claim['machine']}"
        saved = self._saved()
        try:
            issued = self._call("room_instance_hello", {"label": label, "resume": saved})
        except ToolError:
            if saved is None:
                raise
            issued = self._call("room_instance_hello", {"label": label})
        self.instance = issued["instance"]
        self._save(self.instance)
        return self._call("office_hello", {"instance": self.instance, **self._claim})

    def beat(self) -> dict[str, Any]:
        """Один опрос: продлить готовность и ответить на выданные пробы живости."""
        if self.instance is None:
            self.enroll()
        try:
            waited = self._call("office_wait", {"instance": self.instance})
        except ToolError:
            self.enroll()
            waited = self._call("office_wait", {"instance": self.instance})
        for probe in waited.get("probes", []):
            reply = self._call("office_probe_result", {
                "instance": self.instance, "probe_id": probe["probe_id"],
                "answer": probe["challenge"]})
            waited = {**waited, "status": reply.get("current_status", reply.get("status")),
                      "ready_until": reply.get("current_ready_until")}
        return waited

    def leave(self) -> None:
        if self.instance is not None:
            self._call("office_state", {"instance": self.instance, "status": "offline"})


def _client(args: argparse.Namespace) -> Client:
    load_env()
    token = require("ROOM_MCP_TOKEN")
    url = os.environ.get("VERA_MCP_URL", DEFAULT_MCP_URL)
    projects = [p.strip() for p in args.projects.split(",") if p.strip()]
    return Client(lambda name, arguments: call_tool(url, token, name, arguments),
                  projects=projects, machine=args.machine, max_parallel=args.max_parallel)


def _line(state: dict[str, Any]) -> str:
    return f"status={state.get('status')} ready_until={state.get('ready_until')}"


def run(client: Client, interval: float, sleep: Callable[[float], None] = time.sleep,
        beats: int | None = None) -> None:
    """В E1 office_wait не держит соединение (оферов нет), поэтому опрос с паузой;
    с E3 его заменит длинный office_wait."""
    done = 0
    try:
        while beats is None or done < beats:
            print(_line(client.beat()), flush=True)
            done += 1
            sleep(interval)
    finally:
        client.leave()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="office_executor_client")
    parser.add_argument("command", choices=("once", "run"))
    parser.add_argument("--projects", default="", help="заявка: проекты через запятую")
    parser.add_argument("--machine", default=platform.node() or "unknown")
    parser.add_argument("--max-parallel", type=int, default=1)
    parser.add_argument("--interval", type=float, default=60.0)
    args = parser.parse_args(argv)
    client = _client(args)
    try:
        if args.command == "once":
            print(_line(client.beat()), flush=True)
            return 0
        run(client, args.interval)
    except KeyboardInterrupt:
        return 0
    except ToolError as exc:
        print(f"office tools refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
