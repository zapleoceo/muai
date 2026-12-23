"""Пункт «Экран»: короткое движение курсора после минуты простоя.

Включается только вручную в трее и нигде не запоминается. Модуль лишь читает
состояние Windows и переставляет курсор: нажатий, клавиш и настроек здесь нет.
"""
from __future__ import annotations

import logging
import os
import random
import threading
import time

log = logging.getLogger("listener.screen")

IDLE_MS = 60_000
STEP_S = 0.2
# Смещения от исходной точки в пикселях, последнее возвращает курсор на место.
PATH = ((0, 2), (-2, 2), (-2, 4), (0, 4), (0, 2), (2, 2), (2, 0), (0, 0))


class Screen:
    def __init__(self, desktop) -> None:
        self.enabled = False
        self._desktop = desktop
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._due = 0.0

    def set_enabled(self, enabled: bool) -> None:
        """После возврата из выключения курсор больше не двигается: шаг идёт под тем же замком."""
        with self._lock:
            self._cancel.set()
            self._cancel = threading.Event()
            self.enabled = enabled
            self._due = 0.0

    def poll(self) -> None:
        with self._lock:
            if not self.enabled or time.monotonic() < self._due:
                return
            tick = self._desktop.input_tick()
            if tick is None or (self._desktop.now_tick() - tick) & 0xFFFFFFFF < IDLE_MS:
                return
            start = self._desktop.cursor()
            if start is None or not self._desktop.available():
                return
            cancel = self._cancel
            self._due = time.monotonic() + random.randint(10, 27) + random.randint(10, 27)

        expected = start
        for index, (dx, dy) in enumerate(PATH):
            if index and cancel.wait(STEP_S):
                return
            with self._lock:
                if cancel.is_set() or not self._untouched(expected, tick):
                    return
                target = (start[0] + dx, start[1] + dy)
                if not self._desktop.move(target):
                    return
                # Масштаб экрана округляет координаты, поэтому дальше сверяемся с тем,
                # где курсор оказался. Дальше пикселя — его держит край или программа.
                actual = self._desktop.cursor()
                if actual is None or max(abs(actual[0] - target[0]),
                                         abs(actual[1] - target[1])) > 1:
                    return
                expected = actual
                tick = self._desktop.input_tick()

    def _untouched(self, expected: tuple[int, int], tick: int | None) -> bool:
        return (tick is not None
                and self._desktop.available()
                and not self._desktop.button_down()
                and self._desktop.cursor() == expected
                and self._desktop.input_tick() == tick)


def create() -> Screen | None:
    """Нет Windows или нужных функций — нет пункта, запись от этого не зависит."""
    if os.name != "nt":
        return None
    try:
        from vera_listener.windesktop import Desktop
        return Screen(Desktop())
    except (AttributeError, ImportError, OSError) as e:
        log.warning("пункт «Экран» недоступен: %s", e)
        return None
