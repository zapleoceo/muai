"""Ресурсы сервера для расчёта числа прогонов (broker_scale.py): замеры /proc и места по ним.

Нужны свежие замеры: не меньше `MIN_SAMPLES` за `MIN_SPAN`, берётся худшее за `HOST_WINDOW`."""
from __future__ import annotations

import math
import os
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from vera_shared.office.executors.broker_scale_settings import ScaleSettings

#: ядра, которые не отдаются прогонам
CPU_RESERVE = 1
#: swap заполнен больше этой доли — новых прогонов нет
SWAP_MAX_SHARE = 0.6
#: swap вырос за окно замеров больше этого, МБ — память уходит, новых прогонов нет
SWAP_GROWTH_MB = 256
#: давление памяти /proc/pressure/memory some, худшее из avg60 и avg300, % — новых прогонов нет
PSI_MEMORY_MAX = 10.0

HOST_WINDOW = timedelta(minutes=15)
MIN_SAMPLES = 3
MIN_SPAN = timedelta(minutes=2)
#: последний замер старше этого — сервер неизвестен
HOST_FRESH = timedelta(minutes=2)


@dataclass(frozen=True)
class HostSample:
    at: datetime
    cpus: int
    mem_total_mb: float
    mem_available_mb: float
    swap_total_mb: float
    swap_used_mb: float
    #: /proc/pressure/memory some, худшее из avg60 и avg300; None — давление не прочиталось
    psi_memory: float | None = None


def _meminfo(text: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            try:
                out[name.strip()] = float(parts[0]) / 1024  # кБ → МБ
            except ValueError:
                continue
    return out


def _psi_some(text: str) -> float | None:
    """avg300 помнит давление до пересоздания контейнера: своих замеров тогда ещё нет."""
    for line in text.splitlines():
        if line.startswith("some "):
            parts = dict(part.partition("=")[::2] for part in line.split()[1:])
            try:
                worst = max(float(parts["avg60"]), float(parts["avg300"]))
            except (KeyError, ValueError):
                return None
            return worst if math.isfinite(worst) else None
    return None


def parse_host(meminfo: str, psi_memory: str | None, cpus: int | None,
               at: datetime) -> HostSample | None:
    """Замер из /proc. Нет памяти или ядер — None: сервер неизмерим, масштаба нет."""
    mem = _meminfo(meminfo)
    need = ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree")
    if not cpus or cpus < 1 or any(k not in mem for k in need):
        return None
    return HostSample(at, cpus, mem["MemTotal"], mem["MemAvailable"], mem["SwapTotal"],
                      max(0.0, mem["SwapTotal"] - mem["SwapFree"]),
                      _psi_some(psi_memory) if psi_memory else None)


def read_host(now: datetime | None = None) -> HostSample | None:
    """Только чтение /proc. В контейнере без своего cgroup-лимита это память всего сервера."""
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            meminfo = f.read()
    except OSError:
        return None
    try:
        with open("/proc/pressure/memory", encoding="ascii") as f:
            psi: str | None = f.read()
    except OSError:
        psi = None
    return parse_host(meminfo, psi, os.cpu_count(), now or datetime.now(UTC))


@dataclass(frozen=True)
class HostView:
    """Худшее за окно замеров."""
    samples: int
    span: timedelta
    #: сколько прошло с последнего замера
    age: timedelta
    cpus: int
    mem_total_mb: float
    mem_available_mb: float
    swap_total_mb: float
    swap_used_mb: float
    swap_growth_mb: float
    psi_memory: float | None

    @property
    def measured(self) -> bool:
        return (self.samples >= MIN_SAMPLES and self.span >= MIN_SPAN
                and self.age <= HOST_FRESH)

    def text(self) -> str:
        psi = "нет" if self.psi_memory is None else f"{self.psi_memory:.1f}%"
        return (f"сервер: {self.cpus} ядер, память доступна не меньше "
                f"{self.mem_available_mb:.0f} из {self.mem_total_mb:.0f} МБ, swap до "
                f"{self.swap_used_mb:.0f}/{self.swap_total_mb:.0f} МБ (рост "
                f"{self.swap_growth_mb:+.0f}), давление памяти {psi}; замеров "
                f"{self.samples} за {int(self.span.total_seconds() // 60)} мин, последний "
                f"{int(self.age.total_seconds())} с назад")


class HostHistory:
    def __init__(self, window: timedelta = HOST_WINDOW) -> None:
        self._window = window
        self._samples: deque[HostSample] = deque()

    def forget(self) -> None:
        self._samples.clear()

    def add(self, sample: HostSample) -> None:
        self._samples.append(sample)
        self._trim(sample.at)

    def _trim(self, now: datetime) -> None:
        while self._samples and self._samples[0].at < now - self._window:
            self._samples.popleft()

    def view(self, now: datetime) -> HostView | None:
        self._trim(now)
        s = list(self._samples)
        if not s:
            return None
        psi = [x.psi_memory for x in s if x.psi_memory is not None]
        return HostView(len(s), s[-1].at - s[0].at, now - s[-1].at, min(x.cpus for x in s),
                        min(x.mem_total_mb for x in s), min(x.mem_available_mb for x in s),
                        min(x.swap_total_mb for x in s), max(x.swap_used_mb for x in s),
                        s[-1].swap_used_mb - min(x.swap_used_mb for x in s),
                        max(psi) if len(psi) == len(s) else None)


def host_room(view: HostView | None, held: int,
              settings: ScaleSettings) -> tuple[int | None, str]:
    """Сколько новых прогонов выдержит сервер, когда занято held мест. None — сервер неизвестен.

    Часть памяти идущих прогонов уже вычтена из доступной, и полный пик под каждого считает её
    второй раз. Это намеренно: сколько прогон ещё возьмёт, не измерено."""
    if view is None:
        return None, "сервер: замеров нет"
    if not view.measured:
        return None, (f"{view.text()} — мало для решения (нужно {MIN_SAMPLES} за "
                      f"{int(MIN_SPAN.total_seconds() // 60)} мин, последний не старше "
                      f"{int(HOST_FRESH.total_seconds())} с)")
    if view.psi_memory is None:
        return None, f"{view.text()} — давление памяти не читается"
    if view.psi_memory >= PSI_MEMORY_MAX:
        return 0, f"{view.text()} — давление памяти, новых прогонов нет"
    if view.swap_total_mb > 0 and view.swap_used_mb / view.swap_total_mb >= SWAP_MAX_SHARE:
        return 0, f"{view.text()} — swap заполнен, новых прогонов нет"
    if view.swap_growth_mb >= SWAP_GROWTH_MB:
        return 0, f"{view.text()} — swap растёт, новых прогонов нет"
    by_memory = math.floor((view.mem_available_mb - settings.reserve_mb) / settings.run_peak_mb)
    total = max(0, min(max(1, view.cpus - CPU_RESERVE), by_memory))
    return max(0, total - held), (
        f"{view.text()}; на прогон {settings.run_peak_mb:.0f} МБ, запас "
        f"{settings.reserve_mb:.0f} МБ → прогонов на сервере до {total}, занято {held}")
