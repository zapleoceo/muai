"""Сколько серверных исполнителей брокера могут работать сразу (поручение владельца 23.12).

Число N не постоянное: 1..N по ресурсам сервера, лимитам подписки и ёмкости брокера. Решение
принимается заново перед каждым новым прогоном. Идущие прогоны оно не прерывает: N меньше числа
идущих прогонов значит только «новых не брать», и N уменьшается само по мере их завершения.

Флаг `OFFICE_BROKER_AUTOSCALE`:

- `off` (по умолчанию, и пустое значение) — как раньше: у каждого исполнителя `/n` из
  `OFFICE_BROKER_EXECUTORS`, расчёта нет;
- `shadow` — расчёт идёт и пишется в журнал при каждой смене N, а работает прежнее `/n`;
- `on` — новый прогон ставится, только если расчёт оставляет место.

Расчёт строгий: чего не знаем, то запрещает. Новый прогон — только если выполнены все условия:

1. Лимиты подписки (`quota_view`, `quota_room`). Окна `5h` и `week` учётки известны, свежие и
   непротиворечивы. После вычета резервов в каждом остаётся не меньше `QUOTA_FLOOR` (10 %), и
   оценка нового прогона помещается в остаток. Оценка (`OFFICE_BROKER_RUN_QUOTA`) одна на все
   карточки. Резерв держит каждый идущий прогон и каждый, что закончился после замера: замер
   его расхода ещё не видел. Учётка — это провайдер и имя: `owner` у Claude и у Codex разные.
2. Ресурсы сервера (`HostHistory`, `host_room`). Нужны свежие замеры: не меньше `MIN_SAMPLES` за
   `MIN_SPAN`, берётся худшее за `HOST_WINDOW`. Память резервируется под полный пик каждого
   занятого места и нового прогона сверх запаса `reserve_mb`; первый прогон не исключение.
   Прогонов не больше ядер минус `CPU_RESERVE`. Давление памяти, заполненный или растущий swap
   останавливают новые прогоны.
3. Брокер: `free` его ёмкости (там же его собственный `max_parallel` воркера) и общий потолок
   `OFFICE_BROKER_SCALE_MAX` на всех исполнителей сервера (по умолчанию 4, не больше `HARD_MAX`).

Занятые места (`Load`) читаются из базы, и допуск идёт по одному: `ScaleBoard.admission` и
broker_reservations.py. Платных запасных путей, новых учёток и расширения допусков здесь нет."""
from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from vera_shared.office.executors.broker_port import BrokerAccount, BrokerCapacity
from vera_shared.office.executors.broker_reservations import (
    NO_ROOM_LEFT,
    UNGATED,
    Admission,
    Load,
    one_at_a_time,
    read_load,
)

log = logging.getLogger(__name__)

Mode = Literal["off", "shadow", "on"]
MODE_ENV = "OFFICE_BROKER_AUTOSCALE"
MAX_ENV = "OFFICE_BROKER_SCALE_MAX"
RUN_QUOTA_ENV = "OFFICE_BROKER_RUN_QUOTA"
RUN_PEAK_ENV = "OFFICE_BROKER_RUN_PEAK_MB"
RESERVE_ENV = "OFFICE_BROKER_HOST_RESERVE_MB"

#: общий потолок по умолчанию — прежний программный потолок `/n` (MAX_PARALLEL_CAP)
DEFAULT_MAX = 4
#: выше не поднимается даже флагом; office_executors.max_parallel допускает до 16
HARD_MAX = 10

#: окна лимита подписки, без любого из них лимит считается неизвестным
QUOTA_REQUIRED = ("5h", "week")
#: меньше этого остатка окна новые прогоны не ставятся (процентов)
QUOTA_FLOOR = 10.0
#: брокер мерит окна раз в 10 минут; старше этого замер устарел
QUOTA_STALE = timedelta(minutes=30)
#: замер «из будущего» дальше этого — часы расходятся, сведения противоречивы
CLOCK_SKEW = timedelta(minutes=5)
#: оценка расхода одного прогона, процентов окна (резерв, пока пилот не измерил своё)
DEFAULT_RUN_QUOTA = {"5h": 10.0, "week": 2.0}

#: оценка пика памяти одного прогона (CLI агента и его инструменты), МБ; уточняется пилотом
DEFAULT_RUN_PEAK_MB = 1024
#: запас памяти для системы, Веры и брокера, МБ
DEFAULT_RESERVE_MB = 1024
#: ядра, которые не отдаются прогонам
CPU_RESERVE = 1
#: swap заполнен больше этой доли — новых прогонов нет
SWAP_MAX_SHARE = 0.6
#: swap вырос за окно замеров больше этого, МБ — память уходит, новых прогонов нет
SWAP_GROWTH_MB = 256
#: давление памяти /proc/pressure/memory some, худшее из avg60 и avg300, % — новых прогонов нет
PSI_MEMORY_MAX = 10.0

SAMPLE_EVERY_S = 30.0
HOST_WINDOW = timedelta(minutes=15)
MIN_SAMPLES = 3
MIN_SPAN = timedelta(minutes=2)
#: последний замер старше этого — сервер неизвестен
HOST_FRESH = timedelta(minutes=2)
#: как часто занятые места перечитываются вне допуска (заявка исполнителя и журнал)
LOAD_EVERY_S = 10.0
#: ответ capacity старше этого — ёмкость брокера неизвестна
CAPACITY_FRESH = timedelta(minutes=1)


def parse_mode(raw: str | None) -> Mode:
    mode = (raw or "").strip().lower() or "off"
    if mode not in ("off", "shadow", "on"):
        raise ValueError(f"{MODE_ENV} is off, shadow or on, got {raw!r}")
    return mode  # type: ignore[return-value]


def _positive(raw: str | None, env: str, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{env} is a positive number, got {raw!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{env} is a positive number, got {raw!r}")
    return value


def parse_max(raw: str | None) -> int:
    value = _positive(raw, MAX_ENV, DEFAULT_MAX)
    if value != int(value) or value > HARD_MAX:
        raise ValueError(f"{MAX_ENV} is a whole number from 1 to {HARD_MAX}, got {raw!r}")
    return int(value)


def parse_run_quota(raw: str | None) -> dict[str, float]:
    """`5h:10,week:2` — оценка расхода одного прогона в процентах окна."""
    quota = dict(DEFAULT_RUN_QUOTA)
    for entry in (raw or "").split(","):
        if not entry.strip():
            continue
        window, _, value = entry.strip().partition(":")
        if window not in QUOTA_REQUIRED:
            raise ValueError(f"{RUN_QUOTA_ENV} entries look like 5h:10,week:2, got {entry!r}")
        cost = _positive(value, RUN_QUOTA_ENV, 0.0)  # пустое — 0.0, и ниже отказ
        if cost <= 0 or cost > 100:
            raise ValueError(f"{RUN_QUOTA_ENV}: {window} is above 0 and at most 100")
        quota[window] = cost
    return quota


@dataclass(frozen=True)
class ScaleSettings:
    mode: Mode = "off"
    max_total: int = DEFAULT_MAX
    run_quota: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_RUN_QUOTA))
    run_peak_mb: float = DEFAULT_RUN_PEAK_MB
    reserve_mb: float = DEFAULT_RESERVE_MB


def configured_settings() -> ScaleSettings:
    """Флаги читаются при создании цикла: неверное значение роняет старт, а не такт."""
    env = os.environ.get
    return ScaleSettings(parse_mode(env(MODE_ENV)), parse_max(env(MAX_ENV)),
                         parse_run_quota(env(RUN_QUOTA_ENV)),
                         _positive(env(RUN_PEAK_ENV), RUN_PEAK_ENV, DEFAULT_RUN_PEAK_MB),
                         _positive(env(RESERVE_ENV), RESERVE_ENV, DEFAULT_RESERVE_MB))


# --- ресурсы сервера ---------------------------------------------------------------------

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


# --- лимиты подписки ---------------------------------------------------------------------

#: провайдер и имя учётки: одно имя у разных провайдеров — разные подписки
QuotaKey = tuple[str, str]
QuotaState = Literal["ok", "unknown", "stale", "conflict"]


@dataclass(frozen=True)
class QuotaView:
    state: QuotaState
    #: окно → использовано, процентов
    used: dict[str, float]
    reason: str
    #: самый старый из учтённых замеров: прогоны, законченные позже, в нём не видны
    measured_at: datetime | None = None


def _time(raw: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def quota_view(key: QuotaKey, seen: Sequence[BrokerAccount | None],
               now: datetime) -> QuotaView:
    """Окна учётки по ответам capacity всех её исполнителей: по каждому окну берётся последний
    замер. Пусто, нет окна, старый или противоречивый замер — не ok, и новых прогонов нет.
    Окно, которого по ответу провайдера у подписки нет, не ограничивает; хоть одно окно нужно."""
    who = f"учётка {'/'.join(key)}"
    if not seen or any(a is None for a in seen):
        return QuotaView("unknown", {}, f"{who}: брокер не сообщил лимиты")
    # окно → замер, сброс, процент; процента нет — такого окна у подписки нет
    last: dict[str, tuple[datetime, datetime | None, float | None]] = {}
    for account in seen:
        assert account is not None
        if account.account_id != key[1]:
            return QuotaView("conflict", {}, f"{who}: брокер ответил за {account.account_id}")
        windows = {w.window: w for w in account.quota_windows}
        absent = {a.window: a.measured_at for a in account.absent_windows}
        if both := windows.keys() & absent.keys():
            return QuotaView("conflict", {}, f"{who}: окно {', '.join(sorted(both))} и есть, и нет")
        missing = [w for w in QUOTA_REQUIRED if w not in windows and w not in absent]
        if account.quota_unknown or missing:
            why = account.quota_unknown or "нет окна " + ", ".join(missing)
            return QuotaView("unknown", {}, f"{who}: лимиты неизвестны ({why})")
        for name in QUOTA_REQUIRED:
            w = windows.get(name)
            at = _time(w.measured_at if w is not None else absent[name])
            reset = _time(w.resets_at) if w is not None else None
            percent = w.percent_used if w is not None else None
            if at is None or (w is not None and reset is None):
                return QuotaView("unknown", {}, f"{who}: окно {name} без времени")
            if at > now + CLOCK_SKEW:
                return QuotaView("conflict", {}, f"{who}: замер {name} из будущего")
            old = last.get(name)
            if old is not None and old[0] == at and (
                    (old[2] is None) != (percent is None)
                    or abs((old[2] or 0.0) - (percent or 0.0)) > 1.0):
                return QuotaView("conflict", {}, f"{who}: два разных замера {name} на "
                                                 f"{at:%H:%M} UTC")
            if old is None or (at, percent or 0.0) > (old[0], old[2] or 0.0):
                last[name] = (at, reset, percent)
    for name, (at, reset, _) in last.items():
        if now - at > QUOTA_STALE or (reset is not None and reset <= now):
            return QuotaView("stale", {}, f"{who}: замер {name} устарел ({at:%H:%M} UTC)")
    used = {name: percent for name, (_, _, percent) in last.items() if percent is not None}
    if not used:
        return QuotaView("unknown", {}, f"{who}: ни одного действующего окна, остаток неизвестен")
    text = ", ".join(f"{n} осталось {max(0.0, 100 - used[n]):.0f}%" if n in used
                     else f"{n} у подписки нет" for n in QUOTA_REQUIRED)
    return QuotaView("ok", used, f"{who}: {text}", min(last[n][0] for n in used))


def quota_room(view: QuotaView, held: int, run_quota: dict[str, float]) -> tuple[int | None, str]:
    """Сколько новых прогонов учётки можно поставить при held резервах. None — лимиты неизвестны.

    Перед каждым новым прогоном в окне остаётся не меньше QUOTA_FLOOR за вычетом резервов, и его
    оценка помещается в этот остаток."""
    if view.state != "ok":
        return None, f"{view.reason} — новых прогонов нет"
    rooms: list[int] = []
    for name in view.used:
        cost = run_quota[name]
        left = 100.0 - view.used[name] - held * cost
        need = max(QUOTA_FLOOR, cost)
        if left < need:
            return 0, (f"{view.reason}; резервов {held} по {cost:g}% → {name} свободно "
                       f"{max(0.0, left):.0f}%, нужно {need:g}%, новых прогонов нет")
        rooms.append(math.floor((left - need) / cost + 1e-9) + 1)
    each = ", ".join(f"{n} {run_quota[n]:g}%" for n in view.used)
    return min(rooms), f"{view.reason}; резервов {held}, оценка прогона {each} → новых до {min(rooms)}"


# --- решение ------------------------------------------------------------------------------

@dataclass(frozen=True)
class ScalePlan:
    #: сколько прогонов может идти у исполнителя сейчас (идущие плюс новые)
    limit: int
    new: int
    reasons: tuple[str, ...]
    #: False — часть сведений неизвестна, и новых прогонов нет поэтому
    known: bool

    def text(self) -> str:
        how = "" if self.known else " (сведений не хватает)"
        return f"N={self.limit}, новых {self.new}{how}: " + "; ".join(self.reasons)


class Scaled(Protocol):
    """Что расчёт читает у исполнителя (BrokerExecutor)."""
    @property
    def principal(self) -> str: ...

    @property
    def quota_key(self) -> QuotaKey: ...

    @property
    def static_parallel(self) -> int: ...

    @property
    def active(self) -> int: ...

    @property
    def last_capacity(self) -> BrokerCapacity | None: ...

    @property
    def capacity_at(self) -> datetime | None: ...

    @property
    def last_account(self) -> BrokerAccount | None: ...


def plan_for(me: Scaled, everyone: Iterable[Scaled], host: HostView | None, load: Load | None,
             settings: ScaleSettings, now: datetime, *, own: int = 0) -> ScalePlan:
    """load None — занятые места не прочитаны. own=1 — прогон ставится взамен своего же резерва."""
    peers = list(everyone)
    if me not in peers:
        peers.append(me)
    keys = {p.principal: p.quota_key for p in peers}
    same = [p for p in peers if p.quota_key == me.quota_key]

    def mine(principal: str) -> bool:
        # исполнителя убрали из настройки: чья это учётка, неизвестно, и резерв держат все
        return keys.get(principal, me.quota_key) == me.quota_key

    held = load.held if load is not None else ()
    view = quota_view(me.quota_key, [p.last_account for p in same], now)
    unseen = [p for p, at in (load.finished if load is not None else ())
              if view.measured_at is not None and at > view.measured_at and mine(p)]
    on_host = max(0, max(len(held), sum(p.active for p in peers)) - own)
    on_account = max(0, max(sum(map(mine, held)), sum(p.active for p in same)) - own) + len(unseen)

    cap, cap_at = me.last_capacity, me.capacity_at
    if cap_at is None or now - cap_at > CAPACITY_FRESH:
        cap = None
    by_host, host_why = host_room(host, on_host, settings)
    by_quota, quota_why = quota_room(view, on_account, settings.run_quota)
    rooms = [None if load is None else settings.max_total - on_host,
             None if cap is None else cap.free if cap.enabled else 0, by_host, by_quota]
    reasons = (
        "занятые места не прочитаны" if load is None
        else f"потолок {settings.max_total} на сервер, занято {on_host}",
        "брокер: свежей ёмкости нет" if cap is None
        else f"брокер: слотов {cap.slots}, свободно {cap.free}"
             + ("" if cap.enabled else ", профиль выключен"),
        host_why, quota_why)
    known = [room for room in rooms if room is not None]
    new = max(0, min(known)) if len(known) == len(rooms) else 0
    return ScalePlan(me.active + new, new, reasons, len(known) == len(rooms))


class ScaleBoard:
    """Общий для цикла: замеры сервера, занятые места и решение для каждого исполнителя."""

    def __init__(self, settings: ScaleSettings | None = None, *,
                 sampler: Callable[[], HostSample | None] = read_host,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 reader: Callable[[datetime], Awaitable[Load]] = read_load) -> None:
        self.settings = settings if settings is not None else configured_settings()
        self._sampler, self._clock, self._reader = sampler, clock, reader
        self.history = HostHistory()
        self.load: Load | None = None
        self._turn = asyncio.Lock()
        self._members: dict[str, Scaled] = {}
        self._sampled_at = self._loaded_at = float("-inf")
        self._said: dict[str, tuple[int, bool]] = {}

    @property
    def mode(self) -> Mode:
        return self.settings.mode

    @property
    def gated(self) -> bool:
        """Решает расчёт, а не `/n`."""
        return self.mode == "on"

    def join(self, member: Scaled) -> None:
        self._members[member.principal] = member

    def leave(self, principal: str) -> None:
        self._members.pop(principal, None)
        self._said.pop(principal, None)

    def sample(self, *, force: bool = False) -> None:
        """Раз в SAMPLE_EVERY_S, только чтение. Сбой чтения такт не срывает, но прежние замеры
        забываются: сервер неизвестен, пока не наберутся новые."""
        if self.mode == "off":
            return
        now = time.monotonic()
        if not force and now - self._sampled_at < SAMPLE_EVERY_S:
            return
        self._sampled_at = now
        try:
            got = self._sampler()
        except Exception as exc:  # замер — справка, такт прогонов важнее
            log.warning("broker scale: host not sampled (%s)", type(exc).__name__)
            got = None
        if got is None or got.psi_memory is None:
            self.history.forget()
        else:
            self.history.add(got)

    async def refresh(self, *, force: bool = False) -> None:
        """Занятые места из базы. Не прочитались — неизвестны, и новых прогонов нет."""
        if self.mode == "off" or (not force and time.monotonic() - self._loaded_at < LOAD_EVERY_S):
            return
        self._loaded_at = time.monotonic()
        self.load = await self._read_load()

    async def _read_load(self) -> Load | None:
        try:
            return await self._reader(self._clock() - QUOTA_STALE)
        except Exception as exc:  # идущие прогоны доводятся и без расчёта
            log.warning("broker scale: reservations not read (%s)", type(exc).__name__)
            return None

    def plan(self, member: Scaled, *, own: int = 0) -> ScalePlan:
        return self._plan(member, self.load, own)

    def _plan(self, member: Scaled, load: Load | None, own: int) -> ScalePlan:
        now = self._clock()
        return plan_for(member, self._members.values(), self.history.view(now), load,
                        self.settings, now, own=own)

    def limit(self, member: Scaled) -> int:
        """Предел прогонов исполнителя: off — /n; shadow — /n, расчёт в журнал; on — расчёт."""
        if self.mode == "off":
            return member.static_parallel
        plan = self.plan(member)
        said = (plan.limit, plan.known)
        if self._said.get(member.principal) != said:
            self._said[member.principal] = said
            log.info("broker scale %s %s: %s", self.mode, member.principal, plan.text())
        return plan.limit if self.gated else member.static_parallel

    def resumes(self, principal: str) -> bool:
        """Исполнителя ждёт карточка с его незакрытым прогоном: её берут и без места."""
        return self.gated and self.load is not None and principal in self.load.resumable

    @asynccontextmanager
    async def admission(self, member: Scaled) -> AsyncIterator[Admission]:
        """Внутри блока берётся аренда карточки: она и есть резерв. Следующий допуск на этом
        сервере начнётся после блока и увидит её в базе."""
        if not self.gated:
            yield UNGATED
            return
        async with self._turn, one_at_a_time():
            await self.refresh(force=True)
            if self.load is None:
                yield NO_ROOM_LEFT
                return
            yield Admission(self.plan(member).new > 0, self.plan(member, own=1).new > 0)

    async def confirm(self, member: Scaled) -> bool:
        """Перед самой постановкой: под уже взятую аренду место всё ещё есть. Между допуском и
        постановкой могли измениться лимиты, ёмкость брокера и память сервера. Общие занятые места
        не меняются: в них осталась бы аренда, которую отказ брокера сейчас же освободит."""
        return self._plan(member, await self._read_load(), 1).new > 0
