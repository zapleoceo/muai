"""Пауза слушателя: владелец выключает запись на выбранный срок из трея.

Пока пауза идёт, кадры с микрофона и системного звука отбрасываются до
детектора речи: ничего не пишется, не распознаётся и не уходит в мозг,
кодовое слово тоже не слышно. Срок хранится в файле рядом с очередью, чтобы
перезапуск (ребут, падение, автозапуск) не снимал паузу молча: владелец
выключил запись — она остаётся выключенной до срока или до «Продолжить».
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

log = logging.getLogger("listener.pause")

#: Варианты в меню трея: подпись → секунды (None — до снятия вручную).
CHOICES: tuple[tuple[str, float | None], ...] = (
    ("15 минут", 15 * 60),
    ("30 минут", 30 * 60),
    ("1 час", 60 * 60),
    ("2 часа", 2 * 60 * 60),
    ("4 часа", 4 * 60 * 60),
    ("8 часов", 8 * 60 * 60),
    ("До снятия", None),
)


class Pause:
    def __init__(self, path: Path | None = None, clock: Callable[[], float] = time.time):
        self._path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._generation = 0
        #: None — паузы нет; float('inf') — до снятия; иначе epoch конца.
        self._until: float | None = self._load()

    def set(self, seconds: float | None) -> None:
        with self._lock:
            self._generation += 1
            self._until = float("inf") if seconds is None else self._clock() + seconds
            self._save()
        log.info("пауза включена: %s", self.label())

    def checkpoint(self) -> int | None:
        """A pause invalidates earlier recordings even after a quick resume."""
        with self._lock:
            return self._generation if self._until is None else None

    def commit_if_live(self, checkpoint: int, commit: Callable[[], object]) -> None:
        """Serialize the last PTT outbox write with the tray pause action."""
        with self._lock:
            if self._until is None and checkpoint == self._generation:
                commit()

    def clear(self) -> None:
        with self._lock:
            was = self._until is not None
            self._until = None
            self._save()
        if was:
            log.info("пауза снята")

    def active(self) -> bool:
        with self._lock:
            if self._until is None:
                return False
            if self._until > self._clock():
                return True
            self._until = None
            self._save()
        log.info("пауза закончилась по сроку")
        return False

    def label(self) -> str:
        with self._lock:
            until = self._until
        if until is None:
            return ""
        if until == float("inf"):
            return "на паузе до снятия"
        return "на паузе до " + datetime.fromtimestamp(until).strftime("%H:%M")

    def _load(self) -> float | None:
        if self._path is None or not self._path.exists():
            return None
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            # Испорченный файл не должен включать запись тайком: держим паузу
            # до снятия, владелец увидит её в трее и снимет сам.
            log.warning("файл паузы не прочитан (%s) — пауза до снятия", e)
            return float("inf")
        if data.get("forever"):
            return float("inf")
        until = data.get("until")
        return float(until) if isinstance(until, (int, float)) else None

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            if self._until is None:
                self._path.unlink(missing_ok=True)
                return
            forever = self._until == float("inf")
            body = {"forever": forever, "until": None if forever else self._until}
            self._path.write_text(json.dumps(body), encoding="utf-8")
        except OSError as e:
            log.warning("файл паузы не записан: %s", e)
