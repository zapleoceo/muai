"""Цикл слушателя: сообщение или подсказка, ход CLI, доказательство, повтор, остановка.

Сообщение считается обработанным только по курсору сессии, который двигает сам ход через
room_ack. Карточку мог изменить диспетчер, сторож или новое назначение, поэтому изменение
карточки ничего не доказывает.

Сообщение пропускается только при двух условиях сразу: на нём одном слушатель остановился
MAX_PARKS раз, а проверочный ход тем же CLI прошёл. О пропуске Room узнаёт до сдвига позиции.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from room_listener_state import MAX_FAILURES, MAX_PARKS, ListenerState
from room_poll import EXIT_AUTH, EXIT_OK
from room_signal import RoomView, Signal
from room_turn import Outcome, Wake

EXIT_TURNS, EXIT_LIMIT = 4, 7
#: Каждый ход тратит подписку, поэтому сбойный ход повторяется редко и конечное число раз.
TURN_BACKOFF_S = (30.0, 120.0, 600.0, 1800.0)
#: Длинное ожидание идёт короткими шагами: сон ноутбука не должен его растягивать.
SLEEP_STEP_S = 300.0
#: Столько сообщений перечисляет одно задание.
BATCH = 50

log = logging.getLogger("room_supervisor")

Wait = Callable[[int | None], tuple[int, dict[str, Any] | None]]


def hold(state: ListenerState, sleep: Callable[[float], None] = time.sleep) -> None:
    if (left := state.wait_s()) > SLEEP_STEP_S:
        log.warning("%s, pause %.0f s",
                    "subscription limit" if state.limited() else "turn limit reached", left)
    while left > 0:
        sleep(min(left, SLEEP_STEP_S))
        left = state.wait_s()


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
            if stop := self._handle(result):
                return stop

    def _hold(self) -> None:
        """Пока ход запрещён пределом, не опрашивать: Офис не должен считать сессию свободной."""
        hold(self._state, self._sleep)

    def _handle(self, result: dict[str, Any]) -> int:
        """Все накопленные страницы читаются сразу. Не ноль: код, с которым пора остановиться."""
        signals: list[Signal] = []
        page = result
        while messages := page.get("messages") or []:
            signals += self._room.select(messages)
            self._read = self._state.seen = messages[-1]["id"]
            if not page.get("more"):
                break
            page = self._room.page(self._read)
        start = 0
        while start < len(signals):
            # После остановки накопленное идёт по одному: сбойное не тянет за собой соседей.
            size = 1 if signals[start].id <= self._state.single_until else BATCH
            batch = tuple(signals[start:start + size])
            if stop := self._deliver(Wake(batch)):
                return stop
            self._state.move(batch[-1].id)
            start += size
        if self._read is not None:
            self._state.move(self._read)
        # Ход по сообщению сам вызывает room_task_next, отдельный ход по подсказке не нужен.
        if result.get("work_hint") and not signals and self._state.hint_ready():
            return self._deliver(Wake())
        return 0

    def _deliver(self, wake: Wake) -> int:
        last = wake.signals[-1].id if wake.signals else None
        if last is not None:
            self._room.prepare(wake.signals[0].id, last)
        while True:
            self._hold()
            before = self._room.trace() if last is None else frozenset()
            self._state.begin(last)
            outcome = self._turn(wake)
            handled = last is not None and self._room.acknowledged() >= last
            log.info("turn finished code=%s messages=%d acknowledged=%s", outcome.code,
                     len(wake.signals), handled)
            if handled:
                self._state.succeed()
                if outcome.limit and outcome.code:
                    self._pause(outcome)
                return 0
            if outcome.limit:
                if not self._pause(outcome):
                    return EXIT_LIMIT
                continue
            if last is None and outcome.code == 0:
                self._state.settle()
                self._state.hint_done(bool(self._room.trace() - before))
                return 0
            if self._state.failures >= MAX_FAILURES:
                return self._stop(wake, last)
            self._sleep(TURN_BACKOFF_S[min(self._state.failures, len(TURN_BACKOFF_S)) - 1])

    def _pause(self, outcome: Outcome) -> bool:
        """Лимит подписки. False: паузы идут подряд без успешного хода, пора остановиться."""
        until = outcome.limit.until if outcome.limit else None
        allowed = self._state.limit(until)
        log.warning("subscription limit, reset time %s", "given" if until else "unknown")
        self._withdraw()
        if not allowed:
            log.error("the subscription limit repeats after every pause, the listener stops")
            self._room.announce("limit", str(int(self._state.limited_until)), (
                "лимит подписки CLI повторяется после каждой паузы. "
                "Сообщения не потеряны и ждут запуска."))
        return allowed

    def _stop(self, wake: Wake, last: int | None) -> int:
        self._state.park(last)
        if last is None or self._state.parks < MAX_PARKS:
            log.error("turns keep failing, the messages after #%s are kept", self._state.after)
            return EXIT_TURNS
        if not self._cli_works(last):
            log.error("the CLI itself does not work: check its sign-in and its Room connection. "
                      "The messages after #%s are kept", self._state.after)
            self._room.announce("cli", str(last), (
                "проверочный ход не прошёл, CLI не работает или не видит Room. "
                "Сообщения не потеряны и ждут запуска."))
            return EXIT_TURNS
        for item in wake.signals:
            self._room.report_skip(item)
        self._state.skip(last)
        log.error("message #%s skipped, its sender was told", last)
        return 0

    def _cli_works(self, ident: int) -> bool:
        """Дешёвый ход с одним вызовом Room. Вышедший из учётной записи CLI его не пройдёт."""
        target = self._room.probe_target(ident)
        while True:
            self._hold()
            self._state.begin(ident)
            outcome = self._turn(Wake(probe=target))
            passed = self._room.probed() >= target
            log.info("check turn finished code=%s passed=%s", outcome.code, passed)
            if passed or not outcome.limit:
                return passed
            if not self._pause(outcome):
                return False
