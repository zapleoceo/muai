"""Постоянный слушатель Офиса: держит room_inbox_wait и на сигнал запускает ход CLI.

    python vera3/scripts/room_supervisor.py [--env-file путь]

По умолчанию выключен. Включают ключи в локальном файле вне репозитория (~/.vera/room.env):

  ROOM_LISTENER=on              без этого процесс сразу выходит с кодом 0
  ROOM_LISTENER_CLIENT          claude или codex
  ROOM_LISTENER_WORKSPACE       рабочая папка хода
  ROOM_LISTENER_TURN_S          предел одного хода в секундах, по умолчанию 7200
  ROOM_LISTENER_POOL=on         согласие брать карточки из общей очереди, по умолчанию выключено
  ROOM_MCP_TOKEN, ROOM_EXECUTOR_MODEL, ROOM_EXECUTOR_SESSION — как у room_push_listener

Регистрация одна на весь срок процесса: новый resume сменил бы эпоху и оторвал аренды,
взятые прошлым ходом. Пока ход идёт, опроса нет, и через 180 с Офис перестаёт считать
сессию слушающей: занятому исполнителю адресовать нечего.
Коды выхода: 0 — выключен, 2 — отказ регистрации или токена, 3 — уже запущен, 4 — ходы падают,
5 — ROOM_LISTENER_POOL=on, а сервер не знает параметра pool.
"""
from __future__ import annotations

import argparse
import http.client
import logging
import os
import sys
import time
import urllib.error
from collections.abc import Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, TypeVar

from executor_state import StateBusy, StateFile
from room_env import load_env, require
from room_mcp_client import ToolError, call_tool, tool_parameters
from room_poll import BACKOFF_S, EXIT_AUTH, EXIT_OK, poll
from room_registration import (
    RegistrationError,
    checked_call,
    register_listener,
    send_passport,
    session_file,
)
from room_turn import COMMANDS, Wake, build_argv, build_prompt, run_turn

DEFAULT_MCP_URL = "https://dima.veranda.my/mcp"
EXIT_BUSY, EXIT_TURNS, EXIT_POOL = 3, 4, 5
POLL_ROUND_S = 3600.0
DEFAULT_TURN_S = 7200.0
#: Каждый ход тратит подписку, поэтому сбойный ход повторяется редко и конечное число раз.
TURN_BACKOFF_S = (30.0, 120.0, 600.0, 1800.0)
#: Подсказка без сообщений приходит на каждом таймауте, пока свободная карточка не взята.
HINT_PAUSE_S = (300.0, 900.0, 1800.0)
STALE_MARK = "stale_instance"

log = logging.getLogger("room_supervisor")

T = TypeVar("T")

Wait = Callable[[int | None], tuple[int, dict[str, Any] | None]]


class PoolUnsupported(RuntimeError):
    """Согласие включено, но сервер не принимает pool. Не ToolError: иначе poll повторял бы вечно."""


class Supervisor:
    def __init__(self, *, wait: Wait, turn: Callable[[Wake], int], report: Callable[[], None],
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._wait, self._turn, self._report = wait, turn, report
        self._sleep, self._clock = sleep, clock
        self._after: int | None = None
        self._since: int | None = None
        self._work = False
        self._hints = 0
        self._hint_due = 0.0

    def run(self) -> int:
        while True:
            code, result = self._wait(self._after)
            if code == EXIT_AUTH:
                return EXIT_AUTH
            if code != EXIT_OK or result is None:
                continue
            if result.get("passport_request"):
                self._report()
            wake = self._collect(result)
            if wake is not None and not self._deliver(wake):
                return EXIT_TURNS

    def _collect(self, result: dict[str, Any]) -> Wake | None:
        """Накопленные страницы дают один ход. Общие объявления ход не запускают."""
        messages = result.get("messages") or []
        if messages:
            self._after = messages[-1]["id"]
            addressed = [message["id"] for message in messages if message.get("to")]
            if addressed and self._since is None:
                self._since = addressed[0] - 1
        self._work = self._work or bool(result.get("work_hint"))
        if messages and result.get("more"):
            return None
        since, work = self._since, self._work
        self._since, self._work = None, False
        if since is not None:
            self._hints = 0
            self._hint_due = 0.0
            return Wake(since)
        if not work or self._clock() < self._hint_due:
            return None
        return Wake()

    def _deliver(self, wake: Wake) -> bool:
        for pause in (*TURN_BACKOFF_S, None):
            code = self._turn(wake)
            log.info("turn finished code=%s", code)
            if code == 0:
                if wake.after_id is None:
                    pause_s = HINT_PAUSE_S[min(self._hints, len(HINT_PAUSE_S) - 1)]
                    self._hint_due = self._clock() + pause_s
                    self._hints += 1
                return True
            if pause is not None:
                self._sleep(pause)
        return False


def guarded_call(url: str, token: str, name: str, args: dict[str, Any],
                 timeout: float = 30.0) -> dict[str, Any]:
    """Вытесненный handle не оживёт: повторы poll только прятали бы второго владельца метки."""
    try:
        return call_tool(url, token, name, args, timeout)
    except ToolError as exc:
        if STALE_MARK in str(exc):
            raise RegistrationError("instance was replaced") from exc
        raise


def ensure_pool(url: str, token: str) -> None:
    """Старый сервер может отбросить лишний параметр молча, поэтому смотрим схему, а не текст отказа."""
    if "pool" not in tool_parameters(url, token, "room_inbox_wait"):
        raise PoolUnsupported


def pool_call(url: str, token: str, name: str, args: dict[str, Any],
              timeout: float = 30.0) -> dict[str, Any]:
    """Сервер могли откатить на ходу: после отказа сверяем схему. Прочие отказы повторяет poll."""
    try:
        return guarded_call(url, token, name, args, timeout)
    except ToolError:
        if args.get("pool"):
            ensure_pool(url, token)
        raise


def until_online(action: Callable[[], T], sleep: Callable[[float], None] = time.sleep) -> T:
    """После входа в систему сеть появляется не сразу. Отказ сервера повтором не лечится."""
    failures = 0
    while True:
        try:
            return action()
        except urllib.error.HTTPError as exc:
            if exc.code < 500 and exc.code != 429:
                raise RegistrationError(f"HTTP {exc.code}") from exc
            reason = f"HTTP {exc.code}"
        except (OSError, http.client.HTTPException) as exc:
            reason = type(exc).__name__
        failures += 1
        log.warning("registration retry: %s", reason)
        sleep(BACKOFF_S[min(failures, len(BACKOFF_S)) - 1])


def enroll(url: str, token: str, sleep: Callable[[float], None] = time.sleep) -> tuple[str, Path]:
    return until_online(lambda: register_listener(url, token), sleep)


def supervise(url: str, token: str, client: str, workspace: Path, turn_s: float,
              pool: bool = False) -> int:
    session = require("ROOM_EXECUTOR_SESSION")
    argv = build_argv(client)
    if pool:
        until_online(lambda: ensure_pool(url, token))
    instance, rules = enroll(url, token)
    log.info("listening client=%s pool=%s", client, "on" if pool else "off")

    def report() -> None:
        try:
            send_passport(lambda name, args: checked_call(
                lambda n, a: guarded_call(url, token, n, a), name, args, rules), instance)
        except (OSError, http.client.HTTPException, ToolError, ValueError) as exc:
            log.warning("passport skipped: %s", type(exc).__name__)

    return Supervisor(
        wait=lambda after: poll(url, token, after, POLL_ROUND_S, instance=instance,
                                rules_path=rules, session=session, pool=pool,
                                call=pool_call),
        turn=lambda wake: run_turn(argv, build_prompt(instance, session, wake), workspace, turn_s),
        report=report,
    ).run()


def _settings() -> tuple[str, Path, float]:
    client = require("ROOM_LISTENER_CLIENT")
    if client not in COMMANDS:
        raise SystemExit(f"ROOM_LISTENER_CLIENT must be one of {', '.join(COMMANDS)}")
    workspace = Path(require("ROOM_LISTENER_WORKSPACE")).expanduser()
    if not workspace.is_dir():
        raise SystemExit("ROOM_LISTENER_WORKSPACE is not a directory")
    try:
        turn_s = float(os.environ.get("ROOM_LISTENER_TURN_S") or DEFAULT_TURN_S)
    except ValueError:
        turn_s = 0.0
    if not 0 < turn_s <= 86_400:
        raise SystemExit("ROOM_LISTENER_TURN_S must be a number of seconds up to 86400")
    return client, workspace, turn_s


def _pool_enabled() -> bool:
    value = os.environ.get("ROOM_LISTENER_POOL", "").strip().lower()
    if value not in ("", "on", "off"):
        raise SystemExit("ROOM_LISTENER_POOL must be on or off")
    return value == "on"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="room_supervisor")
    parser.add_argument("--env-file", type=Path, default=None)
    args = parser.parse_args(argv)
    load_env(args.env_file)
    if os.environ.get("ROOM_LISTENER", "").strip().lower() != "on":
        print("room supervisor is off: set ROOM_LISTENER=on")
        return 0
    client, workspace, turn_s = _settings()
    pool = _pool_enabled()
    url, token = os.environ.get("VERA_MCP_URL", DEFAULT_MCP_URL), require("ROOM_MCP_TOKEN")
    session = require("ROOM_EXECUTOR_SESSION")
    # pythonw из планировщика не имеет stderr, поэтому причина остановки остаётся в файле.
    handler = RotatingFileHandler(session_file(url, session, ".log"), maxBytes=200_000,
                                  backupCount=1, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        with StateFile(session_file(url, session, ".supervisor.json")):
            code = supervise(url, token, client, workspace, turn_s, pool)
    except StateBusy:
        log.warning("already running")
        return EXIT_BUSY
    except KeyboardInterrupt:
        return 0
    except PoolUnsupported:
        log.error("stopped: pool_unsupported")
        print("room supervisor stopped: pool_unsupported. The server does not know "
              "room_inbox_wait(pool): update the server or set ROOM_LISTENER_POOL=off",
              file=sys.stderr)
        return EXIT_POOL
    except (RegistrationError, ToolError, FileNotFoundError) as exc:
        # Текст ToolError пришёл с сервера и может содержать лишнее: пишем только вид отказа.
        reason = "registration_conflict" if "registration_conflict" in str(exc) else type(exc).__name__
        log.error("stopped: %s", reason)
        print(f"room supervisor stopped: {reason}", file=sys.stderr)
        return EXIT_AUTH
    log.error("stopped with code %s", code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
