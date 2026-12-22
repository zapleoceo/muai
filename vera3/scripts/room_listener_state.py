"""Память слушателя между перезапусками: что обработано, сколько ходов потрачено, когда стоять.

Задача Windows поднимает процесс раз в час. Без этого файла каждый запуск обнулял бы счёт
сбоев и пределы ходов. Время настенное: монотонные часы не переживают перезапуск. Файл пишется
в двух копиях. Если потеряны обе, позицию отдаёт сервер (settle_position в room_supervisor).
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
#: Третья остановка подряд на одном сообщении: проверяем CLI и, если он работает, пропускаем его.
MAX_PARKS = 3
#: Остановленный слушатель ждёт нового сообщения или этот срок.
PARK_S = 12 * HOUR_S
#: Пауза, если CLI не назвал время сброса лимита, и запас после названного времени.
LIMIT_PAUSE_S, LIMIT_MARGIN_S = 3 * HOUR_S, 120.0
#: Столько пауз по лимиту подряд без успешного хода, затем остановка с кодом 7.
MAX_LIMITS = 4
#: Более далёкий срок в файле испорчен: недельный лимит короче.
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


def _best(copies: list[dict[str, Any]]) -> dict[str, Any]:
    """Первая копия с позицией, иначе первая читаемая."""
    readable = [data for data in copies if data]
    placed = [data for data in readable if _message_id(data.get("after")) is not None]
    return (placed or readable or [{}])[0]


class ListenerState:
    def __init__(self, path: Path, limits: Limits, clock: Callable[[], float] = time.time) -> None:
        self._paths = (path, path.with_name(f"{path.name}.bak"))
        self._limits, self._clock = limits, clock
        data = _best([read_private(copy) for copy in self._paths])
        self.after = _message_id(data.get("after"))
        self.seen = _message_id(data.get("seen"))
        self.pending = _message_id(data.get("pending"))
        self.parked_on = _message_id(data.get("parked_on"))
        self.single_until = _message_id(data.get("single_until")) or 0
        self.failures = int(_number(data.get("failures")))
        self.parks = int(_number(data.get("parks")))
        self.limits = int(_number(data.get("limits")))
        self.hints = int(_number(data.get("hints")))
        self.hint_due = _number(data.get("hint_due"))
        self.parked_until = _number(data.get("parked_until"))
        self.limited_until = _number(data.get("limited_until"))
        self._latest = _number(data.get("clock"))
        turns = data.get("turns")
        self.turns = [_number(at) for at in turns] if isinstance(turns, list) else []
        child = data.get("child")
        self.child: dict[str, Any] | None = child if isinstance(child, dict) else None
        if not data and any(copy.exists() for copy in self._paths):
            self.distrust()

    def distrust(self) -> None:
        """Счёт ходов потерян. Считаем часовой предел выбранным, а не свободным."""
        self.turns = [self._now()] * self._limits.hour

    def _now(self) -> float:
        """Часы перевели назад: сдвигаем записанные сроки, чтобы остаток каждого не изменился."""
        now = self._clock()
        back = self._latest - now
        if self._latest and back > 0:
            self.turns = [at - back for at in self.turns]
            self.hint_due = max(0.0, self.hint_due - back)
            self.parked_until = max(0.0, self.parked_until - back)
            self.limited_until = max(0.0, self.limited_until - back)
        self._latest = now
        return now

    def save(self) -> None:
        self._now()
        data = {
            "after": self.after, "seen": self.seen, "pending": self.pending,
            "parked_on": self.parked_on, "single_until": self.single_until,
            "failures": self.failures, "parks": self.parks, "limits": self.limits,
            "hints": self.hints, "hint_due": self.hint_due, "parked_until": self.parked_until,
            "limited_until": self.limited_until, "clock": self._latest,
            "turns": self.turns, "child": self.child}
        for path in self._paths:
            write_private(path, data)

    def move(self, ident: int) -> None:
        """Всё до ident включительно обработано или не относится к этой сессии."""
        if self.after is None or ident > self.after:
            self.after = ident
            self.seen = max(self.seen or 0, ident)
            self.save()

    def wait_s(self) -> float:
        """Сколько ждать до следующего разрешённого хода."""
        now = self._now()
        self.turns = sorted(at for at in self.turns if now - DAY_S < at <= now)
        due = now
        if self.turns:
            due = max(due, self.turns[-1] + self._limits.gap_s)
        for count, period in ((self._limits.hour, HOUR_S), (self._limits.day, DAY_S)):
            if len(self.turns) >= count:
                due = max(due, self.turns[-count] + period)
        if self.limited():
            due = max(due, self.limited_until)
        return due - now

    def limited(self) -> bool:
        now = self._now()  # до чтения срока: он мог сдвинуться вместе с часами
        return 0 < self.limited_until - now <= LIMIT_MAX_S

    def limit(self, until: float | None) -> bool:
        """Лимит подписки: ход не считается сбоем, до сброса ходов нет.

        False: пауз подряд слишком много, слушатель должен остановиться."""
        now = self._now()
        self.limited_until = (now + LIMIT_PAUSE_S if until is None or until <= now
                              else until + LIMIT_MARGIN_S)
        self.failures = max(0, self.failures - 1)
        self.limits += 1
        allowed = self.limits < MAX_LIMITS
        if not allowed:
            self.parked_until = now + PARK_S
        self.save()
        return allowed

    def begin(self, pending: int | None = None) -> None:
        """Записать ход до запуска. Авария посреди хода остаётся попыткой и сбоем."""
        self.turns.append(self._now())
        self.failures += 1
        self.pending = pending
        self.save()

    def settle(self) -> None:
        """Ход по подсказке вышел с кодом 0. Это не сбой, но и не доказательство: счёт прежний."""
        self.failures = max(0, self.failures - 1)
        self.limits = 0
        self.save()

    def remember(self, child: dict[str, Any] | None) -> None:
        self.child = child
        self.save()

    def _clear(self) -> None:
        self.failures = self.parks = self.limits = 0
        self.pending = self.parked_on = None

    def succeed(self) -> None:
        """Ход подтвердил сообщения через room_ack."""
        self._clear()
        self.save()

    def hint_ready(self) -> bool:
        now = self._now()
        return not 0 < self.hint_due - now <= HINT_PAUSE_S[-1]

    def hint_done(self, worked: bool) -> None:
        """Сколько ждать до хода по следующей подсказке. Работа сбрасывает паузу."""
        self.hints = 0 if worked else self.hints + 1
        step = min(max(self.hints, 1), len(HINT_PAUSE_S)) - 1
        self.hint_due = self._now() + HINT_PAUSE_S[step]
        self.save()

    def park(self, ident: int | None) -> None:
        """Остановиться на сообщении ident. Остановки на разных сообщениях не складываются."""
        self.parks = self.parks + 1 if ident == self.parked_on else 1
        self.parked_on = ident
        self.parked_until = self._now() + PARK_S
        self.single_until = max(self.single_until, self.seen or 0)
        self.save()

    def skip(self, ident: int) -> None:
        """Сообщение не обработано, и об этом уже сказано в Room."""
        self._clear()
        self.parked_until = 0.0
        self.after = max(self.after or 0, ident)
        self.save()

    def parked(self) -> bool:
        """Остановленный запуск сразу выходит, поэтому сдвиг часов назад сохраняется здесь.

        Иначе каждый часовой запуск начинал бы паузу заново, пока часы не догонят старое время."""
        before = self._latest
        now = self._now()
        if now < before:
            self.save()
        return 0 < self.parked_until - now <= PARK_S

    def unpark(self) -> None:
        """Разрешить одну попытку: следующий сбой или лимит снова остановит слушателя."""
        if self.parked_until:
            self.parked_until = 0.0
            self.failures = min(self.failures, MAX_FAILURES - 1)
            self.limits = min(self.limits, MAX_LIMITS - 1)
            self.save()

    def resume(self) -> None:
        """Человек исправил причину. Позиция и пределы ходов остаются."""
        self._clear()
        self.parked_until = self.limited_until = 0.0
        self.save()
