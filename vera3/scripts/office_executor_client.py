"""Минимальный клиент исполнителя Офиса v2 для машины с сессиями Claude (E1, канарейка A).

Регистрирует машину исполнителем и держит её живой: room_instance_hello → office_hello →
цикл office_wait (ответы на пробы живости; оферы канарейки — executor_offers: accept только
при свежем маяке живой сессии, затем передача ей задачи) → office_state offline при выходе.
Только стандартная библиотека Python 3.12; токен — ROOM_MCP_TOKEN из окружения или ~/.vera/room.env, handle
экземпляра — в ~/.vera/office_executor.json (оба вне репозитория, не печатаются).

    OFFICE_EXECUTOR_ACCOUNT — публичное имя принципала этого подключения в Офисе.
    python vera3/scripts/office_executor_client.py once --projects Vera,SIM
    python vera3/scripts/office_executor_client.py run --projects Vera,SIM --interval 30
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
from pathlib import Path
from typing import Any

from executor_offers import OfferHandler
from executor_state import STATE_FILE, StateBusy, StateFile
from office_access_probe import DEFAULT_TTL_S, answer_access_probe
from room_env import load_env, require
from room_mcp_client import ToolError, call_tool
from room_registration import RegistrationError, checked_call, save_and_ack

DEFAULT_MCP_URL = "https://dima.veranda.my/mcp"
#: токен уходит только сюда, по HTTPS и без переадресаций (room #8825)
ALLOWED_ORIGINS = frozenset({"https://dima.veranda.my"})
RUNTIME = "claude-code"
ACCESS_REFRESH_S = DEFAULT_TTL_S * 2 // 3
#: коды явных отказов сервера (vera_mcp/tool_errors.REFUSALS); прочие отказы непрозрачны
STALE_MARK = "stale_instance"
NO_EXECUTOR_MARK = "hello_required"
DISABLED_MARK = "tools_disabled"
Call = Callable[[str, dict[str, Any]], dict[str, Any]]


def error_code(exc: BaseException) -> str:
    """Наружу — только общий код, не текст ответа сервера."""
    text = str(exc)
    if isinstance(exc, ToolError):
        if text in {"invalid_executor_passport", "workspace_requires_passport_and_one_project"}:
            return text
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
                 offers: OfferHandler | None = None, account: str | None = None,
                 runtime: str = RUNTIME, session: str | None = None,
                 passport: dict[str, Any] | None = None, workspace_id: str | None = None) -> None:
        self._call, self._state, self._offers = call, state, offers
        self._claim: dict[str, Any] = {
            "runtime": runtime, "machine": machine,
            "projects_available": projects, "max_parallel": max_parallel,
        }
        if account is not None:
            self._claim.update(account=_account(account), registration_version=2)
        if passport is not None:
            if not account:
                raise ToolError("invalid_executor_passport")
            self._claim.update(model=passport["model"], registration_version=3)
            if passport.get("provider_account"):
                self._claim["provider_account"] = passport["provider_account"]
        if session:
            self._claim["session"] = session
        if workspace_id and (passport is None or len(projects) != 1):
            raise ToolError("workspace_requires_passport_and_one_project")
        self._workspace = (workspace_id, projects[0]) if workspace_id else None
        self._access_refresh_at = 0.0
        self.instance: str | None = None

    def _new_instance(self, resume: str | None) -> str:
        label = self._claim.get("session") or f"office-executor@{self._claim['machine']}"
        arguments = {"label": label}
        method = "room_instance_hello"
        if self._claim.get("registration_version") == 3:
            method = "room_executor_register"
            arguments["model"] = self._claim["model"]["declared"]
            if self._claim.get("session"):
                arguments["session"] = self._claim["session"]
        try:
            issued = self._call(method, {**arguments, "resume": resume})
        except ToolError as exc:
            # новый экземпляр — только если сервер явно отверг сохранённый handle
            if resume is None or STALE_MARK not in str(exc):
                raise
            issued = self._call(method, arguments)
        self._state.save(issued["instance"])
        if method == "room_executor_register":
            save_and_ack(self._call, issued["instance"], issued.get("rules"), self._state.path.with_suffix(".rules.md"))
        return issued["instance"]

    def enroll(self) -> dict[str, Any]:
        self.instance = self._new_instance(self._state.load())
        hello = self._hello()
        # Only the initial registration of this epoch. Repeating hello must not reset work or usage.
        if hello.get("next_step") == "office_report" and self._claim.get("registration_version") == 3:
            self._call("office_report", {"instance": self.instance, "model": self._claim.get("model")})
        return hello

    def _hello(self) -> dict[str, Any]:
        self._access_refresh_at = 0.0
        return self._call("office_hello", {"instance": self.instance, **self._claim})

    def _workspace_access(self, instance: str, status: str) -> str:
        if self._workspace is None or status != "ready":
            return "not_ready"
        if time.monotonic() < self._access_refresh_at:
            return "ok"
        outcome = answer_access_probe(self._call, instance, *self._workspace)
        if outcome == "ok":
            self._access_refresh_at = time.monotonic() + ACCESS_REFRESH_S
        return outcome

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
        if self._workspace is not None:
            assert self.instance is not None
            waited["workspace_access"] = self._workspace_access(self.instance, waited.get("status", ""))
        if self._offers is not None and (self._workspace is None or waited["workspace_access"] == "ok"):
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
    passport = None
    if args.model:
        label = os.environ.get("OFFICE_PROVIDER_ACCOUNT", "").strip()
        if label and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", label):
            raise ToolError("invalid_executor_passport")
        model = {"declared": args.model}
        if args.effort:
            model["effort"] = args.effort
        provider_account = {"label": label}
        if args.provider:
            provider_account["provider"] = args.provider
        passport = {"model": model, **({"provider_account": provider_account} if label else {})}
    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return call_tool(url, token, name, arguments, opener=opener)

    def protected(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return checked_call(call, name, args, state.path.with_suffix(".rules.md"))

    return Client(call, projects=projects, machine=args.machine,
                  max_parallel=args.max_parallel, state=state, offers=OfferHandler(protected) if passport else None,
                  account=account, runtime=args.runtime, session=args.session,
                  passport=passport, workspace_id=args.workspace_id)


def _line(state: dict[str, Any]) -> str:
    handled = " ".join(state.get("handled", []))
    access = state.get("workspace_access")
    return (f"status={state.get('status')} ready_until={state.get('ready_until')}"
            + (f" workspace_access={access}" if access else "")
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
    parser.add_argument("--projects", default="", help="comma-separated project names")
    parser.add_argument("--runtime", default=RUNTIME)
    parser.add_argument("--session")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--provider")
    parser.add_argument("--workspace-id", help="approved workspace ID for one project")
    parser.add_argument("--state-file", type=Path, default=STATE_FILE)
    parser.add_argument("--machine", default=platform.node() or "unknown")
    parser.add_argument("--max-parallel", type=int, default=1)
    parser.add_argument("--interval", type=float, default=30.0)
    args = parser.parse_args(argv)
    try:
        with StateFile(args.state_file) as state:
            client = _client(args, state)
            if args.command == "once":
                print(_line(client.beat()), flush=True)
            else:
                run(client, args.interval)
    except KeyboardInterrupt:
        return 0
    except (ToolError, RegistrationError, StateBusy, urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        print(f"office executor client: {error_code(exc)}", file=sys.stderr)
        return 3 if isinstance(exc, StateBusy) else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
