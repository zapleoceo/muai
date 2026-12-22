"""Постоянный слушатель Офиса: держит room_inbox_wait и на сигнал запускает ход CLI.

    python vera3/scripts/room_supervisor.py [--env-file путь]

По умолчанию выключен. Включают ключи в локальном файле вне репозитория (~/.vera/room.env):

  ROOM_LISTENER=on              без этого процесс сразу выходит с кодом 0
  ROOM_LISTENER_CLIENT          claude или codex
  ROOM_LISTENER_WORKSPACE       рабочая папка хода
  ROOM_LISTENER_TURN_S          предел одного хода в секундах, по умолчанию 7200
  ROOM_LISTENER_POOL=on         согласие брать карточки из общей очереди, по умолчанию выключено
  ROOM_LISTENER_MAX_HOUR        предел ходов за час, по умолчанию 6
  ROOM_LISTENER_MAX_DAY         предел ходов за сутки, по умолчанию 40
  ROOM_MCP_TOKEN, ROOM_EXECUTOR_MODEL, ROOM_EXECUTOR_SESSION — как у room_push_listener

Регистрация одна на весь срок процесса: новый resume сменил бы эпоху и оторвал аренды,
взятые прошлым ходом. Пока идёт ход или исчерпан предел, опроса нет, и через 180 с Офис
перестаёт считать сессию слушающей: занятому исполнителю адресовать нечего.
Обработанное, сбои и пределы хранит room_listener_state, перезапуск их не обнуляет.
Исчерпанный лимит подписки (room_limits) не сбой: согласие pool снимается, ходов нет до сброса.
Коды выхода: 0 — выключен, 2 — отказ регистрации или токена, 3 — уже запущен, 4 — ходы падают,
5 — ROOM_LISTENER_POOL=on, а сервер не знает параметра pool, 6 — нельзя гарантировать
остановку прошлого хода или сохранить состояние.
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
from room_guard import GuardError, adopt_children, identify, reap
from room_listener_state import MAX_FAILURES, Limits, ListenerState
from room_mcp_client import ToolError, call_tool, tool_parameters
from room_poll import BACKOFF_S, EXIT_AUTH, EXIT_OK, poll
from room_registration import (
    RegistrationError,
    bound_session,
    checked_call,
    register_listener,
    send_passport,
    session_file,
)
from room_signal import BODY_CHARS, RoomView, Signal
from room_turn import COMMANDS, Outcome, Wake, build_argv, build_prompt, run_turn

DEFAULT_MCP_URL = "https://dima.veranda.my/mcp"
EXIT_BUSY, EXIT_TURNS, EXIT_POOL, EXIT_GUARD = 3, 4, 5, 6
POLL_ROUND_S = 3600.0
DEFAULT_TURN_S = 7200.0
#: Каждый ход тратит подписку, поэтому сбойный ход повторяется редко и конечное число раз.
TURN_BACKOFF_S = (30.0, 120.0, 600.0, 1800.0)
#: Длинное ожидание идёт короткими шагами: сон ноутбука не должен его растягивать.
SLEEP_STEP_S = 300.0
#: Столько сообщений перечисляет одно задание.
BATCH = 50
#: К учётной записи dot приходят личные уведомления владельца, а под ней работают и разработчики.
REFUSED = frozenset({"dot"})
STALE_MARK = "stale_instance"

log = logging.getLogger("room_supervisor")

T = TypeVar("T")

Wait = Callable[[int | None], tuple[int, dict[str, Any] | None]]


class PoolUnsupported(RuntimeError):
    """Согласие включено, но сервер не принимает pool. Не ToolError: иначе poll повторял бы вечно."""


class InstanceReplaced(RegistrationError):
    """Handle вытеснен другим подключением с той же меткой."""


class Supervisor:
    def __init__(self, *, wait: Wait, turn: Callable[[Wake], Outcome], report: Callable[[], None],
                 room: RoomView, state: ListenerState,
                 withdraw: Callable[[], None] = lambda: None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._wait, self._turn, self._report = wait, turn, report
        self._room, self._state, self._sleep = room, state, sleep
        self._withdraw = withdraw
        self._read = state.after

    def run(self) -> int:
        while True:
            self._hold()
            code, result = self._wait(self._read)
            if code == EXIT_AUTH:
                log.error("Room refused the token, the registration or the rules")
                return EXIT_AUTH
            if code != EXIT_OK or result is None:
                continue
            if result.get("passport_request"):
                self._report()
            if not self._handle(result):
                return EXIT_TURNS

    def _hold(self) -> None:
        """Пока ход запрещён пределом, не опрашивать: Офис не должен считать сессию свободной."""
        hold(self._state, self._sleep)

    def _handle(self, result: dict[str, Any]) -> bool:
        """Все накопленные страницы читаются сразу. False — ходы падают, пора остановиться."""
        signals: list[Signal] = []
        page = result
        while messages := page.get("messages") or []:
            signals += self._room.select(messages)
            self._read = self._state.seen = messages[-1]["id"]
            if not page.get("more"):
                break
            page = self._room.page(self._read)
        for start in range(0, len(signals), BATCH):
            batch = tuple(signals[start:start + BATCH])
            if not self._deliver(Wake(batch)):
                return False
            self._state.move(batch[-1].id)
        if self._read is not None:
            self._state.move(self._read)
        # Ход по сообщению сам вызывает room_task_next, отдельный ход по подсказке не нужен.
        if result.get("work_hint") and not signals and self._state.hint_ready():
            return self._deliver(Wake())
        return True

    def _deliver(self, wake: Wake) -> bool:
        while True:
            self._hold()
            before = self._room.trace()
            self._state.begin()
            outcome = self._turn(wake)
            code = outcome.code
            worked = code == 0 and bool(self._room.trace() - before)
            log.info("turn finished code=%s messages=%d worked=%s", code, len(wake.signals), worked)
            if outcome.limit and not worked:
                self._state.limit(outcome.limit.until)
                log.warning("subscription limit, reset time %s",
                            "given" if outcome.limit.until else "unknown")
                self._withdraw()
                continue
            if worked or (code == 0 and self._accepted(wake)):
                self._state.succeed()
                if worked or not wake.signals:
                    self._state.hint_done(worked)
                return True
            if self._state.failures >= MAX_FAILURES:
                if self._state.park():
                    log.error("messages up to #%s dropped after repeated failures", self._state.after)
                return False
            self._sleep(TURN_BACKOFF_S[min(self._state.failures, len(TURN_BACKOFF_S)) - 1])

    def _accepted(self, wake: Wake) -> bool:
        """Код 0 сам по себе ничего не доказывает: CLI мог не дойти до Room."""
        return not wake.signals or self._room.acknowledged() >= wake.signals[-1].id


def hold(state: ListenerState, sleep: Callable[[float], None] = time.sleep) -> None:
    if (left := state.wait_s()) > SLEEP_STEP_S:
        log.warning("%s, pause %.0f s",
                    "subscription limit" if state.limited() else "turn limit reached", left)
    while left > 0:
        sleep(min(left, SLEEP_STEP_S))
        left = state.wait_s()


def guarded_call(url: str, token: str, name: str, args: dict[str, Any],
                 timeout: float = 30.0) -> dict[str, Any]:
    """Вытесненный handle не оживёт: повторы poll только прятали бы второго владельца метки."""
    try:
        return call_tool(url, token, name, args, timeout)
    except ToolError as exc:
        if STALE_MARK in str(exc):
            log.error("instance was replaced")
            raise InstanceReplaced("instance was replaced") from exc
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


def steady(action: Callable[[], T], sleep: Callable[[float], None] = time.sleep) -> T:
    """Короткий сбой не должен стоить регистрации. Долгий завершает процесс, состояние уже на диске."""
    reason = ""
    for pause in (*BACKOFF_S, None):
        try:
            return action()
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise RegistrationError(f"HTTP {exc.code}") from exc
            reason = f"HTTP {exc.code}"
        except (OSError, http.client.HTTPException, ToolError, ValueError) as exc:
            reason = type(exc).__name__
        if pause is not None:
            sleep(pause)
    raise RegistrationError(f"Room is unavailable: {reason}")


def enroll(url: str, token: str, sleep: Callable[[float], None] = time.sleep) -> tuple[str, Path]:
    return until_online(lambda: register_listener(url, token, recover=True, refuse=REFUSED), sleep)


def _view(url: str, token: str, instance: str, rules: Path, session: str) -> RoomView:
    def call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return steady(lambda: checked_call(
            lambda n, a: guarded_call(url, token, n, a), name, args, rules))

    return RoomView(call, instance, session)


def _has_news(room: RoomView, seen: int | None) -> bool:
    """Пришло ли после остановки сообщение для этой сессии. Чтение не делает её слушающей."""
    after = seen
    while after is not None:
        page = room.page(after)
        messages = page.get("messages") or []
        if room.select(messages):
            return True
        if not messages or not page.get("more"):
            return False
        after = messages[-1]["id"]
    return False


def may_start(url: str, token: str, session: str, state: ListenerState) -> bool:
    """После кода 4 часовой запуск ходов не даёт: нужно новое сообщение или конец паузы."""
    if state.parked():
        handle = StateFile(session_file(url, session, ".json")).load()
        if handle is None:
            return False
        room = _view(url, token, handle, session_file(url, session, ".md"), bound_session(url, session))
        try:
            if not _has_news(room, state.seen):
                return False
        except RegistrationError as exc:
            log.warning("still stopped: %s", exc)
            return False
    elif state.failures >= MAX_FAILURES and not state.parked_until:
        state.park()  # авария случилась между последним сбоем и записью остановки
        return False
    state.unpark()
    return True


def supervise(url: str, token: str, client: str, workspace: Path, turn_s: float,
              pool: bool = False, limits: Limits | None = None) -> int:
    requested = require("ROOM_EXECUTOR_SESSION")
    argv = build_argv(client)
    state = ListenerState(session_file(url, requested, ".listener.json"), limits or Limits())
    adopt_children()
    if reap(state.child):
        log.warning("a turn of the previous listener was stopped")
    if state.child:
        state.remember(None)
    if not may_start(url, token, requested, state):
        log.error("stopped after failed turns, waiting for a new message or the end of the pause")
        return EXIT_TURNS
    hold(state)  # до регистрации: сессия без права на ход не должна выглядеть свободной
    if pool:
        until_online(lambda: ensure_pool(url, token))
    instance, rules = enroll(url, token)
    session = bound_session(url, requested)
    if session != requested:
        log.warning("a registration reply was lost, the label is now %s", session)
    room = _view(url, token, instance, rules, session)
    if state.after is None:
        state.move(room.tail())
    log.info("listening client=%s pool=%s", client, "on" if pool else "off")

    def report() -> None:
        try:
            send_passport(lambda name, args: checked_call(
                lambda n, a: guarded_call(url, token, n, a), name, args, rules), instance)
        except InstanceReplaced:
            raise
        except (OSError, http.client.HTTPException, ToolError, RegistrationError, ValueError) as exc:
            log.warning("passport skipped: %s", type(exc).__name__)

    def withdraw() -> None:
        """Опрос без pool снимает согласие сразу, иначе оно жило бы ещё до 180 с."""
        if pool:
            try:
                guarded_call(url, token, "room_inbox_wait", {
                    "instance": instance, "session": session, "timeout_s": 1,
                    "max_body_chars": BODY_CHARS, "limit": 1})
            except (OSError, http.client.HTTPException, ToolError, ValueError) as exc:
                log.warning("pool consent expires by itself: %s", type(exc).__name__)

    def turn(wake: Wake) -> Outcome:
        outcome = run_turn(argv, build_prompt(instance, session, room.consumer, wake), workspace, turn_s,
                           lambda pid: state.remember(identify(pid)))
        state.remember(None)
        return outcome

    return Supervisor(
        wait=lambda after: poll(url, token, after, POLL_ROUND_S, instance=instance,
                                rules_path=rules, session=session, pool=pool,
                                body_chars=BODY_CHARS, call=pool_call),
        turn=turn, report=report, room=room, state=state, withdraw=withdraw,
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


def _limits() -> Limits:
    values = {}
    for name, field, top in (("ROOM_LISTENER_MAX_HOUR", "hour", 60), ("ROOM_LISTENER_MAX_DAY", "day", 500)):
        text = os.environ.get(name, "").strip()
        if not text:
            continue
        if not (text.isascii() and text.isdigit() and 1 <= int(text) <= top):
            raise SystemExit(f"{name} must be a whole number from 1 to {top}")
        values[field] = int(text)
    return Limits(**values)


def _start_log(url: str, session: str) -> None:
    """pythonw из планировщика не имеет stderr, поэтому причина остановки остаётся в файле."""
    path = session_file(url, session, ".log")
    if not session:
        path = path.with_name("listener-setup.log")
    handler = RotatingFileHandler(path, maxBytes=200_000, backupCount=1, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(message)s")


def _reason(exc: Exception) -> str:
    """Текст ToolError пришёл с сервера и может содержать лишнее: пишем только вид отказа."""
    if "registration_conflict" in str(exc):
        return "registration_conflict"
    return str(exc) if isinstance(exc, RegistrationError | GuardError) else type(exc).__name__


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="room_supervisor")
    parser.add_argument("--env-file", type=Path, default=None)
    args = parser.parse_args(argv)
    load_env(args.env_file)
    if os.environ.get("ROOM_LISTENER", "").strip().lower() != "on":
        print("room supervisor is off: set ROOM_LISTENER=on")
        return 0
    url = os.environ.get("VERA_MCP_URL", DEFAULT_MCP_URL)
    _start_log(url, os.environ.get("ROOM_EXECUTOR_SESSION", ""))
    try:
        client, workspace, turn_s = _settings()
        pool, limits = _pool_enabled(), _limits()
        token, session = require("ROOM_MCP_TOKEN"), require("ROOM_EXECUTOR_SESSION")
        require("ROOM_EXECUTOR_MODEL")
    except SystemExit as exc:
        log.error("settings: %s", exc)  # в тексте только имена ключей
        raise
    try:
        with StateFile(session_file(url, session, ".supervisor.json")):
            code = supervise(url, token, client, workspace, turn_s, pool, limits)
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
        log.error("stopped: %s", _reason(exc))
        print(f"room supervisor stopped: {_reason(exc)}", file=sys.stderr)
        return EXIT_AUTH
    except (GuardError, OSError) as exc:
        log.error("stopped: %s", _reason(exc))
        print(f"room supervisor stopped: {_reason(exc)}", file=sys.stderr)
        return EXIT_GUARD
    except Exception as exc:
        log.error("crashed: %s", type(exc).__name__)
        raise
    log.error("stopped with code %s", code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
