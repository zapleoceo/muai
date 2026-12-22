"""Память слушателя между перезапусками: что обработано, сколько ходов потрачено, когда стоять.

Задача Windows поднимает процесс раз в час. Без этого файла каждый запуск обнулял бы счёт
сбоев и пределы ходов. Время настенное: монотонные часы не переживают перезапуск.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from executor_state import read_private, write_private

HOUR_S, DAY_S = 3600.0, 86_400.0
#: Столько ходов подряд может упасть до остановки с кодом 4.
MAX_FAILURES = 5
#: На третьей остановке подряд пачка сообщений считается безнадёжной и пропускается.
MAX_PARKS = 3
#: Остановленный слушатель ждёт нового сообщения или этот срок.
PARK_S = 12 * HOUR_S
#: Пауза, если CLI не назвал время сброса лимита, и запас после названного времени.
LIMIT_PAUSE_S, LIMIT_MARGIN_S = 3 * HOUR_S, 120.0
#: Более далёкий срок в файле означает переведённые часы: недельный лимит короче.
LIMIT_MAX_S = 9 * DAY_S
#: Подсказка о работе приходит на каждом таймауте. Пустые ходы по ней становятся всё реже.
HINT_PAUSE_S = (300.0, 900.0, 1800.0, HOUR_S, 3 * HOUR_S)


@dataclass(frozen=True)
class Limits:
    """Пределы ходов: каждый тратит подписку, а два слушателя могут будить друг друга."""

    hour: int = 6
    day: int = 40
    gap_s: float = 60.0


def _number(value: Any) -> float:
    return float(value) if type(value) in (int, float) and value >= 0 else 0.0


def _message_id(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


class ListenerState:
    def __init__(self, path: Path, limits: Limits, clock: Callable[[], float] = time.time) -> None:
        self._path, self._limits, self._clock = path, limits, clock
        data = read_private(path)
        self.after = _message_id(data.get("after"))
        self.seen = _message_id(data.get("seen"))
        self.failures = int(_number(data.get("failures")))
        self.parks = int(_number(data.get("parks")))
        self.hints = int(_number(data.get("hints")))
        self.hint_due = _number(data.get("hint_due"))
        self.parked_until = _number(data.get("parked_until"))
        self.limited_until = _number(data.get("limited_until"))
        turns = data.get("turns")
        self.turns = [_number(at) for at in turns] if isinstance(turns, list) else []
        child = data.get("child")
        self.child: dict[str, Any] | None = child if isinstance(child, dict) else None
        if not data and path.exists():
            # Счёт потерян вместе с файлом. Считаем часовой предел выбранным, а не свободным.
            self.turns = [clock()] * limits.hour

    def save(self) -> None:
        write_private(self._path, {
            "after": self.after, "seen": self.seen, "failures": self.failures,
            "parks": self.parks, "hints": self.hints, "hint_due": self.hint_due, "parked_until": self.parked_until,
            "limited_until": self.limited_until,
            "turns": self.turns, "child": self.child})

    def move(self, ident: int) -> None:
        """Всё до ident включительно обработано или не относится к этой сессии."""
        if self.after is None or ident > self.after:
            self.after = ident
            self.seen = max(self.seen or 0, ident)
            self.save()

    def wait_s(self) -> float:
        """Сколько ждать до следующего разрешённого хода."""
        now = self._clock()
        self.turns = sorted(at for at in self.turns if now - DAY_S < at <= now)
        due = now
        if self.turns:
            due = max(due, self.turns[-1] + self._limits.gap_s)
        for count, period in ((self._limits.hour, HOUR_S), (self._limits.day, DAY_S)):
            if len(self.turns) >= count:
                due = max(due, self.turns[-count] + period)
        if self.limited(now):
            due = max(due, self.limited_until)
        return due - now

    def limited(self, now: float | None = None) -> bool:
        return 0 < self.limited_until - (self._clock() if now is None else now) <= LIMIT_MAX_S

    def limit(self, until: float | None) -> None:
        """Лимит подписки: ход не считается сбоем, до сброса ходов нет."""
        now = self._clock()
        self.limited_until = (now + LIMIT_PAUSE_S if until is None or until <= now
                              else until + LIMIT_MARGIN_S)
        self.failures = max(0, self.failures - 1)
        self.save()

    def begin(self) -> None:
        """Записать ход до запуска. Авария посреди хода остаётся попыткой и сбоем."""
        self.turns.append(self._clock())
        self.failures += 1
        self.save()

    def remember(self, child: dict[str, Any] | None) -> None:
        self.child = child
        self.save()

    def succeed(self) -> None:
        self.failures = self.parks = 0
        self.save()

    def hint_ready(self) -> bool:
        # Срок дальше самой длинной паузы означает переведённые назад часы.
        return not 0 < self.hint_due - self._clock() <= HINT_PAUSE_S[-1]

    def hint_done(self, worked: bool) -> None:
        """Сколько ждать до хода по следующей подсказке. Работа сбрасывает паузу."""
        self.hints = 0 if worked else self.hints + 1
        step = min(max(self.hints, 1), len(HINT_PAUSE_S)) - 1
        self.hint_due = self._clock() + HINT_PAUSE_S[step]
        self.save()

    def park(self) -> bool:
        """Остановиться. True: пачка сообщений признана безнадёжной и больше не повторится."""
        self.parked_until = self._clock() + PARK_S
        self.parks += 1
        dropped = self.parks >= MAX_PARKS and self.seen is not None and self.seen != self.after
        if dropped:
            self.after = self.seen
        self.save()
        return dropped

    def parked(self) -> bool:
        return 0 < self.parked_until - self._clock() <= PARK_S

    def unpark(self) -> None:
        """Разрешить одну попытку: следующий сбой снова остановит слушателя."""
        if self.parked_until:
            self.parked_until, self.failures = 0.0, MAX_FAILURES - 1
            self.save()
