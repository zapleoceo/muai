"""Минимальный клиент исполнителя Офиса v2 для машины с сессиями Claude (E1, канарейка A).

Регистрирует машину исполнителем и держит её живой: room_instance_hello → office_hello →
цикл office_wait (ответы на пробы живости; оферы канарейки — executor_offers: accept только
при свежем маяке живой сессии, затем передача ей задачи) → office_state offline при выходе.
Только стандартная библиотека Python 3.12; токен — ROOM_MCP_TOKEN из окружения или ~/.vera/room.env, handle
экземпляра — в ~/.vera/office_executor.json (оба вне репозитория, не печатаются).

    OFFICE_EXECUTOR_ACCOUNT — публичное имя принципала этого подключения в Офисе.
    python vera3/scripts/office_executor_client.py once --projects Vera,SIM
    python vera3/scripts/office_executor_client.py run --projects Vera,SIM --interval 60
"""
from __future__ import annotations

import argparse
import os
import platform
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from executor_offers import OfferHandler
from executor_state import STATE_FILE, StateBusy, StateFile
from room_env import load_env, require
from room_mcp_client import ToolError, call_tool

DEFAULT_MCP_URL = "https://dima.veranda.my/mcp"
#: токен уходит только сюда, по HTTPS и без переадресаций (room #8825)
ALLOWED_ORIGINS = frozenset({"https://dima.veranda.my"})
RUNTIME = "claude-code"
#: коды явных отказов сервера (vera_mcp/tool_errors.REFUSALS); прочие отказы непрозрачны
STALE_MARK = "stale_instance"
NO_EXECUTOR_MARK = "hello_required"
DISABLED_MARK = "tools_disabled"
Call = Callable[[str, dict[str, Any]], dict[str, Any]]


def error_code(exc: BaseException) -> str:
    """Наружу — только общий код, не текст ответа сервера."""
    text = str(exc)
    if isinstance(exc, ToolError):
        if text == "invalid executor account":
            return "invalid_executor_account"
        if DISABLED_MARK in text:
            return DISABLED_MARK
        if STALE_MARK in text:
            return STALE_MARK
        return "tool_refused"
    if isinstance(exc, StateBusy):
        return "already_running"
    return "transport_error"


class Client:
    def __init__(self, call: Call, *, projects: list[str], machine: str,
                 max_parallel: int, state: StateFile,
                 offers: OfferHandler | None = None, account: str | None = None) -> None:
        self._call, self._state, self._offers = call, state, offers
        self._claim = {"runtime": RUNTIME, "machine": machine,
                       "projects_available": projects, "max_parallel": max_parallel}
        if account is not None:
            self._claim.update(account=_account(account), registration_version=2)
        self.instance: str | None = None

    def _new_instance(self, resume: str | None) -> str:
        label = f"office-executor@{self._claim['machine']}"
        try:
            issued = self._call("room_instance_hello", {"label": label, "resume": resume})
        except ToolError as exc:
            # новый экземпляр — только если сервер явно отверг сохранённый handle
            if resume is None or STALE_MARK not in str(exc):
                raise
            issued = self._call("room_instance_hello", {"label": label})
        self._state.save(issued["instance"])
        return issued["instance"]

    def enroll(self) -> dict[str, Any]:
        self.instance = self._new_instance(self._state.load())
        return self._hello()

    def _hello(self) -> dict[str, Any]:
        return self._call("office_hello", {"instance": self.instance, **self._claim})

    def beat(self) -> dict[str, Any]:
        """Один опрос: продлить готовность и ответить на выданные пробы живости."""
        if self.instance is None:
            self.enroll()
        try:
            waited = self._call("office_wait", {"instance": self.instance})
        except ToolError as exc:
            if STALE_MARK in str(exc):
                self.enroll()
            elif NO_EXECUTOR_MARK in str(exc):
                self._hello()
            else:
                raise
            waited = self._call("office_wait", {"instance": self.instance})
        for probe in waited.get("probes", []):
            reply = self._call("office_probe_result", {
                "instance": self.instance, "probe_id": probe["probe_id"],
                "answer": probe["challenge"]})
            waited = {**waited, "status": reply.get("current_status", reply.get("status")),
                      "ready_until": reply.get("current_ready_until")}
        if self._offers is not None:
            waited["handled"] = [self._offers.handle(self.instance, offer)
                                 for offer in waited.get("offers", [])]
        return waited

    def leave(self) -> None:
        if self.instance is not None:
            self._call("office_state", {"instance": self.instance, "status": "offline"})


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any,
                         newurl: str) -> None:
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def checked_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    if parts.scheme != "https" or origin not in ALLOWED_ORIGINS:
        raise SystemExit(f"VERA_MCP_URL must be one of {', '.join(sorted(ALLOWED_ORIGINS))}")
    return url


def _account(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
        raise ToolError("invalid executor account")
    return value


def _client(args: argparse.Namespace, state: StateFile) -> Client:
    load_env()
    account = _account(os.environ.get("OFFICE_EXECUTOR_ACCOUNT", ""))
    token = require("ROOM_MCP_TOKEN")
    url = checked_url(os.environ.get("VERA_MCP_URL", DEFAULT_MCP_URL))
    opener = urllib.request.build_opener(_NoRedirect).open
    projects = [p.strip() for p in args.projects.split(",") if p.strip()]
    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return call_tool(url, token, name, arguments, opener=opener)

    return Client(call, projects=projects, machine=args.machine,
                  max_parallel=args.max_parallel, state=state, offers=OfferHandler(call), account=account)


def _line(state: dict[str, Any]) -> str:
    handled = " ".join(state.get("handled", []))
    return (f"status={state.get('status')} ready_until={state.get('ready_until')}"
            + (f" offers={handled}" if handled else ""))


def run(client: Client, interval: float, sleep: Callable[[float], None] = time.sleep,
        beats: int | None = None) -> None:
    """В E1 office_wait не держит соединение (оферов нет), поэтому опрос с паузой; с E3 его
    заменит длинный office_wait. Сетевой сбой — пропуск такта, не новый экземпляр."""
    done = 0
    try:
        while beats is None or done < beats:
            try:
                print(_line(client.beat()), flush=True)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                print(f"skip: {error_code(exc)}", file=sys.stderr, flush=True)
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
    try:
        with StateFile(STATE_FILE) as state:
            client = _client(args, state)
            if args.command == "once":
                print(_line(client.beat()), flush=True)
            else:
                run(client, args.interval)
    except KeyboardInterrupt:
        return 0
    except (ToolError, StateBusy, urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        print(f"office executor client: {error_code(exc)}", file=sys.stderr)
        return 3 if isinstance(exc, StateBusy) else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
