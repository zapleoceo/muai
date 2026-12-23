"""Сколько серверных исполнителей брокера могут работать сразу (поручение владельца 23.12).

Число N не постоянное: 1..N по ресурсам сервера, лимитам подписки и ёмкости брокера. Решение
принимается заново перед каждым новым прогоном. Идущие прогоны оно не прерывает: N меньше числа
идущих прогонов значит только «новых не брать», и N уменьшается само по мере их завершения.

Флаг `OFFICE_BROKER_AUTOSCALE`:

- `off` (по умолчанию, и пустое значение) — как раньше: у каждого исполнителя `/n` из
  `OFFICE_BROKER_EXECUTORS`, расчёта нет;
- `shadow` — расчёт идёт и пишется в журнал при каждой смене N, а работает прежнее `/n`;
- `on` — новый прогон ставится, только если расчёт оставляет место.

Новый прогон — только если выполнены все известные условия:

1. Лимиты подписки (`quota_view`). Каждое окно `5h` и `week` учётки известно, свежее и
   непротиворечиво, в нём остаётся не меньше `QUOTA_FLOOR` (10 %), и оценка расхода всех
   прогонов учётки — идущих и нового — помещается в остаток выше этих 10 %. Оценка
   (`RunQuota`, `OFFICE_BROKER_RUN_QUOTA`) — резерв на прогон, а не измерение: до accept
   офер непрозрачен, задачу прочитать нельзя. Прогоны всех исполнителей одной учётки
   считаются вместе (общий аккаунт).
2. Ресурсы сервера (`HostHistory`). Один замер не норма: нужно не меньше `MIN_SAMPLES` замеров
   за `MIN_SPAN`, и берётся худшее за `HOST_WINDOW` — наименьшая доступная память, наибольший
   swap и давление. Новый прогон получает `run_peak_mb` памяти сверх запаса системы и брокера
   `reserve_mb`, а прогонов на сервере не больше ядер минус `CPU_RESERVE`. Давление памяти,
   заполненный или растущий swap останавливают новые прогоны.
3. Брокер: `free` его ёмкости (там же его собственный `max_parallel` воркера) и общий потолок
   `OFFICE_BROKER_SCALE_MAX` на всех исполнителей сервера (по умолчанию 4, не больше `HARD_MAX`).

Лимиты неизвестны, устарели или противоречат друг другу, либо замеров мало — автоматически
не масштабируется: остаётся прежнее `/n` исполнителя, и то лишь если известные условия его
пропускают. Исчерпанное окно (меньше 10 %) или давление на сервере — новых прогонов нет совсем.
Платных запасных путей, новых учёток и расширения допусков здесь нет.

Цикл исполнителей работает одной копией под сеансовой блокировкой, такты исполнителей идут
по очереди, поэтому между расчётом и постановкой прогона другой исполнитель места не займёт."""
from __future__ import annotations

import logging
import math
import os
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from vera_shared.office.executors.broker_port import BrokerAccount, BrokerCapacity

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
#: давление памяти /proc/pressure/memory some avg60, % — новых прогонов нет
PSI_MEMORY_MAX = 10.0

SAMPLE_EVERY_S = 30.0
HOST_WINDOW = timedelta(minutes=15)
MIN_SAMPLES = 3
MIN_SPAN = timedelta(minutes=2)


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
    #: /proc/pressure/memory some avg60; None — ядро давление не сообщает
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


def _psi_some_avg60(text: str) -> float | None:
    for line in text.splitlines():
        if line.startswith("some "):
            for part in line.split()[1:]:
                key, _, value = part.partition("=")
                if key == "avg60":
                    try:
                        return float(value)
                    except ValueError:
                        return None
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
                      _psi_some_avg60(psi_memory) if psi_memory else None)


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
    cpus: int
    mem_total_mb: float
    mem_available_mb: float
    swap_total_mb: float
    swap_used_mb: float
    swap_growth_mb: float
    psi_memory: float | None

    @property
    def measured(self) -> bool:
        return self.samples >= MIN_SAMPLES and self.span >= MIN_SPAN

    def text(self) -> str:
        psi = "нет" if self.psi_memory is None else f"{self.psi_memory:.1f}%"
        return (f"сервер: {self.cpus} ядер, память доступна не меньше "
                f"{self.mem_available_mb:.0f} из {self.mem_total_mb:.0f} МБ, swap до "
                f"{self.swap_used_mb:.0f}/{self.swap_total_mb:.0f} МБ (рост "
                f"{self.swap_growth_mb:+.0f}), давление памяти {psi}; замеров "
                f"{self.samples} за {int(self.span.total_seconds() // 60)} мин")


class HostHistory:
    def __init__(self, window: timedelta = HOST_WINDOW) -> None:
        self._window = window
        self._samples: deque[HostSample] = deque()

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
        return HostView(len(s), s[-1].at - s[0].at, min(x.cpus for x in s),
                        min(x.mem_total_mb for x in s), min(x.mem_available_mb for x in s),
                        min(x.swap_total_mb for x in s), max(x.swap_used_mb for x in s),
                        s[-1].swap_used_mb - min(x.swap_used_mb for x in s),
                        max(psi) if psi else None)


def host_room(view: HostView | None, active_host: int,
              settings: ScaleSettings) -> tuple[int | None, str]:
    """Сколько новых прогонов выдержит сервер. None — замеров мало, автоматически не решаем."""
    if view is None:
        return None, "сервер: замеров нет"
    if not view.measured:
        return None, (f"{view.text()} — мало для решения (нужно {MIN_SAMPLES} за "
                      f"{int(MIN_SPAN.total_seconds() // 60)} мин)")
    if view.psi_memory is not None and view.psi_memory >= PSI_MEMORY_MAX:
        return 0, f"{view.text()} — давление памяти, новых прогонов нет"
    if view.swap_total_mb > 0 and view.swap_used_mb / view.swap_total_mb >= SWAP_MAX_SHARE:
        return 0, f"{view.text()} — swap заполнен, новых прогонов нет"
    if view.swap_growth_mb >= SWAP_GROWTH_MB:
        return 0, f"{view.text()} — swap растёт, новых прогонов нет"
    by_memory = math.floor((view.mem_available_mb - settings.reserve_mb) / settings.run_peak_mb)
    by_cpu = max(1, view.cpus - CPU_RESERVE)
    # один прогон сервер держал всегда: без давления первый не запрещается
    total = max(1, min(by_cpu, active_host + max(0, by_memory)))
    room = max(0, total - active_host)
    return room, (f"{view.text()}; на прогон {settings.run_peak_mb:.0f} МБ, запас "
                  f"{settings.reserve_mb:.0f} МБ → прогонов на сервере до {total}")


# --- лимиты подписки ---------------------------------------------------------------------

QuotaState = Literal["ok", "unknown", "stale", "conflict"]


@dataclass(frozen=True)
class QuotaView:
    state: QuotaState
    #: окно → использовано, процентов (самое осторожное из замеров исполнителей учётки)
    used: dict[str, float]
    reason: str


def _time(raw: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def quota_view(account_id: str, seen: Sequence[BrokerAccount | None],
               now: datetime) -> QuotaView:
    """Окна учётки по ответам capacity всех её исполнителей. Пусто, нет окна, старый или
    противоречивый замер — не ok: тогда автоматически не масштабируется."""
    if not seen or any(a is None for a in seen):
        return QuotaView("unknown", {}, f"учётка {account_id}: брокер не сообщил лимиты")
    used: dict[str, float] = {}
    measured: dict[str, dict[datetime, float]] = {}
    for account in seen:
        assert account is not None
        if account.account_id != account_id:
            return QuotaView("conflict", {}, f"учётка {account_id}: брокер ответил за "
                                             f"{account.account_id}")
        windows = {w.window: w for w in account.quota_windows}
        missing = [w for w in QUOTA_REQUIRED if w not in windows]
        if account.quota_unknown or missing:
            why = account.quota_unknown or "нет окна " + ", ".join(missing)
            return QuotaView("unknown", {}, f"учётка {account_id}: лимиты неизвестны ({why})")
        for name in QUOTA_REQUIRED:
            w = windows[name]
            at, reset = _time(w.measured_at), _time(w.resets_at)
            if at is None or reset is None:
                return QuotaView("unknown", {}, f"учётка {account_id}: окно {name} без времени")
            if at > now + CLOCK_SKEW:
                return QuotaView("conflict", {}, f"учётка {account_id}: замер {name} из будущего")
            if now - at > QUOTA_STALE or reset <= now:
                return QuotaView("stale", {}, f"учётка {account_id}: замер {name} устарел "
                                              f"({at:%H:%M} UTC)")
            earlier = measured.setdefault(name, {}).get(at)
            if earlier is not None and abs(earlier - w.percent_used) > 1.0:
                return QuotaView("conflict", {}, f"учётка {account_id}: два разных замера "
                                                 f"{name} на {at:%H:%M} UTC")
            measured[name][at] = w.percent_used
            used[name] = max(used.get(name, 0.0), w.percent_used)
    text = ", ".join(f"{n} осталось {max(0.0, 100 - used[n]):.0f}%" for n in QUOTA_REQUIRED)
    return QuotaView("ok", used, f"учётка {account_id}: {text}")


def quota_room(view: QuotaView, active_account: int,
               run_quota: dict[str, float]) -> tuple[int | None, str]:
    """Сколько новых прогонов учётки помещается выше 10 % каждого окна с резервом на идущие."""
    if view.state != "ok":
        return None, view.reason
    fits: list[int] = []
    for name in QUOTA_REQUIRED:
        left = 100.0 - view.used[name]
        if left < QUOTA_FLOOR:
            return 0, f"{view.reason} — окно {name} меньше {QUOTA_FLOOR:.0f}%, новых прогонов нет"
        fits.append(math.floor((left - QUOTA_FLOOR) / run_quota[name]))
    total = min(fits)
    room = max(0, total - active_account)
    cost = ", ".join(f"{n} {run_quota[n]:g}%" for n in QUOTA_REQUIRED)
    return room, (f"{view.reason}; оценка прогона {cost} → прогонов учётки до {total}, "
                  f"идёт {active_account}")


# --- решение ------------------------------------------------------------------------------

@dataclass(frozen=True)
class ScalePlan:
    #: сколько прогонов может идти у исполнителя сейчас (идущие плюс новые)
    limit: int
    new: int
    reasons: tuple[str, ...]
    #: False — часть сведений неизвестна, действует прежнее /n исполнителя
    automatic: bool

    def text(self) -> str:
        how = "по расчёту" if self.automatic else "без автомасштаба, прежнее /n"
        return f"N={self.limit}, новых {self.new} ({how}): " + "; ".join(self.reasons)


class Scaled(Protocol):
    """Что расчёт читает у исполнителя (BrokerExecutor)."""
    @property
    def principal(self) -> str: ...

    @property
    def account_id(self) -> str: ...

    @property
    def static_parallel(self) -> int: ...

    @property
    def active(self) -> int: ...

    @property
    def last_capacity(self) -> BrokerCapacity | None: ...

    @property
    def last_account(self) -> BrokerAccount | None: ...


def plan_for(me: Scaled, everyone: Iterable[Scaled], host: HostView | None,
             settings: ScaleSettings, now: datetime) -> ScalePlan:
    peers = list(everyone)
    if me not in peers:
        peers.append(me)
    active_host = sum(p.active for p in peers)
    same = [p for p in peers if p.account_id == me.account_id]
    active_account = sum(p.active for p in same)
    reasons: list[str] = []

    rooms: list[int] = [settings.max_total - active_host]
    reasons.append(f"потолок {settings.max_total} на сервер, идёт {active_host}")
    cap = me.last_capacity
    if cap is not None:
        rooms.append(cap.free if cap.enabled else 0)
        reasons.append(f"брокер: слотов {cap.slots}, свободно {cap.free}"
                       + ("" if cap.enabled else ", профиль выключен"))
    else:
        reasons.append("брокер: ёмкость ещё не читалась")
    by_host, why = host_room(host, active_host, settings)
    reasons.append(why)
    q_view = quota_view(me.account_id, [p.last_account for p in same], now)
    by_quota, why = quota_room(q_view, active_account, settings.run_quota)
    reasons.append(why)
    automatic = by_host is not None and by_quota is not None and cap is not None
    rooms += [r for r in (by_host, by_quota) if r is not None]
    if not automatic:
        rooms.append(me.static_parallel - me.active)
    new = max(0, min(rooms))
    return ScalePlan(me.active + new, new, tuple(reasons), automatic)


class ScaleBoard:
    """Общий для цикла: замеры сервера и решение для каждого исполнителя."""

    def __init__(self, settings: ScaleSettings | None = None, *,
                 sampler: Callable[[], HostSample | None] = read_host,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.settings = settings if settings is not None else configured_settings()
        self._sampler, self._clock = sampler, clock
        self.history = HostHistory()
        self._members: dict[str, Scaled] = {}
        self._sampled_at = float("-inf")
        self._said: dict[str, tuple[int, bool]] = {}

    @property
    def mode(self) -> Mode:
        return self.settings.mode

    def join(self, member: Scaled) -> None:
        self._members[member.principal] = member

    def leave(self, principal: str) -> None:
        self._members.pop(principal, None)
        self._said.pop(principal, None)

    def sample(self, *, force: bool = False) -> None:
        """Раз в SAMPLE_EVERY_S, только чтение. Сбой чтения — пропуск замера, а не такта."""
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
            return
        if got is not None:
            self.history.add(got)

    def plan(self, member: Scaled) -> ScalePlan:
        now = self._clock()
        return plan_for(member, self._members.values(), self.history.view(now),
                        self.settings, now)

    def limit(self, member: Scaled) -> int:
        """Предел прогонов исполнителя: off — /n; shadow — /n, расчёт в журнал; on — расчёт."""
        if self.mode == "off":
            return member.static_parallel
        plan = self.plan(member)
        said = (plan.limit, plan.automatic)
        if self._said.get(member.principal) != said:
            self._said[member.principal] = said
            log.info("broker scale %s %s: %s", self.mode, member.principal, plan.text())
        return plan.limit if self.mode == "on" else member.static_parallel
