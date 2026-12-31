"""Server executor concurrency from host resources and Broker capacity.

Subscription exhaustion is reported by the Broker; Office does not predict consumption.
The off/shadow/on modes preserve their existing host admission behavior.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from vera_shared.office.executors.broker_quota import QUOTA_STALE, quota_view
from vera_shared.office.executors.broker_reservations import (
    NO_ROOM_LEFT,
    UNGATED,
    Admission,
    Load,
    one_at_a_time,
    read_load,
)
from vera_shared.office.executors.broker_scale_host import HostHistory, HostSample, read_host
from vera_shared.office.executors.broker_scale_log import ScaleJournal, scale_record
from vera_shared.office.executors.broker_scale_plan import Scaled, ScalePlan, plan_for
from vera_shared.office.executors.broker_scale_settings import (
    Mode,
    ScaleSettings,
    configured_settings,
)

log = logging.getLogger(__name__)

SAMPLE_EVERY_S = 30.0
#: как часто занятые места перечитываются вне допуска (заявка исполнителя и журнал)
LOAD_EVERY_S = 10.0


class ScaleBoard:
    """Общий для цикла: замеры сервера, занятые места и решение для каждого исполнителя."""

    def __init__(self, settings: ScaleSettings | None = None, *,
                 sampler: Callable[[], HostSample | None] = read_host,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 reader: Callable[[datetime], Awaitable[Load]] = read_load,
                 journal: ScaleJournal | None = None) -> None:
        self.settings = settings if settings is not None else configured_settings()
        self._sampler, self._clock, self._reader = sampler, clock, reader
        #: записи расчёта в базе (broker_scale_log.py); пишет `flush_log`
        self.journal = journal if journal is not None else ScaleJournal()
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

    def gated_for(self, member: Scaled) -> bool:
        """An opt-in Kimi worker always uses the reservation and resource gate in shadow.
        Existing workers retain their original static limits while the global mode is shadow."""
        return self.gated or (self.mode == "shadow" and member.login[0] == "opencode")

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

    def plan(self, member: Scaled, *, own: str | None = None) -> ScalePlan:
        return self._plan(member, self.load, own)

    def _plan(self, member: Scaled, load: Load | None, own: str | None) -> ScalePlan:
        now = self._clock()
        return plan_for(member, self._members.values(), self.history.view(now), load,
                        self.settings, now, own=own)

    def limit(self, member: Scaled) -> int:
        """Предел прогонов исполнителя: off — /n; shadow — /n, расчёт в журнал; on — расчёт."""
        if self.mode == "off":
            return member.static_parallel
        plan = self.plan(member)
        said = (plan.limit, plan.known)
        changed = self._said.get(member.principal) != said
        if changed:
            self._said[member.principal] = said
            log.info("broker scale %s %s: %s", self.mode, member.principal, plan.text())
        self._remember(member, plan, changed)
        return plan.limit if self.gated_for(member) else member.static_parallel

    def _remember(self, member: Scaled, plan: ScalePlan, changed: bool) -> None:
        """Строка для базы при смене решения и раз в WRITE_EVERY. На решение не влияет."""
        now = self._clock()
        if not self.journal.due(member.principal, now, changed=changed):
            return
        try:
            used = quota_view(member, self._members.values(), now).used
            self.journal.note(scale_record(now, self.mode, member.principal, plan,
                                           self.history.view(now), used))
        except Exception as exc:  # запись — справка, решение важнее
            log.warning("broker scale: log line not built (%s)", type(exc).__name__)

    async def flush_log(self) -> None:
        """Записи расчёта в базу, из такта цикла. При off ничего не пишет."""
        if self.mode != "off":
            await self.journal.flush(self._clock())

    def resumes(self, principal: str) -> bool:
        """Исполнителя ждёт карточка с его незакрытым прогоном: её берут и без места."""
        member = self._members.get(principal)
        gated = self.gated or (member is not None and self.gated_for(member))
        return gated and self.load is not None and principal in self.load.resumable

    @asynccontextmanager
    async def admission(self, member: Scaled) -> AsyncIterator[Admission]:
        """Внутри блока берётся аренда карточки: она и есть резерв. Следующий допуск на этом
        сервере начнётся после блока и увидит её в базе."""
        if not self.gated_for(member):
            yield UNGATED
            return
        async with self._turn, one_at_a_time():
            await self.refresh(force=True)
            if self.load is None:
                yield NO_ROOM_LEFT
                return
            cards = self.load.cards
            again = {who for who in set(cards.values()) if self.plan(member, own=who).new > 0}
            yield Admission(self.plan(member).new > 0,
                            frozenset(card for card, who in cards.items() if who in again))

    async def confirm(self, member: Scaled, room: str, task_id: str) -> bool:
        """Перед самой постановкой: под уже взятую аренду место всё ещё есть. Между допуском и
        постановкой могли измениться лимиты, ёмкость брокера и память сервера. Общие занятые места
        не меняются: в них осталась бы аренда, которую отказ брокера сейчас же освободит."""
        load = await self._read_load()
        own = load.cards.get((room, task_id)) if load is not None else None
        return self._plan(member, load, own).new > 0
