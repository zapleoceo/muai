"""Записи расчёта `broker scale` в базе (таблица office_broker_scale_log, миграция 132).

Журнал контейнера бота пропадает при каждой выкладке, база остаётся. `ScaleBoard.limit`
синхронный, поэтому он только запоминает решение (`ScaleJournal.note`), а пишет
`ScaleJournal.flush` из такта цикла. Строка — при смене решения и не реже раза в `WRITE_EVERY`
на исполнителя, чтобы был виден ход памяти. При `off` доска сюда ничего не передаёт. Сбой
записи и запись дольше `WRITE_TIMEOUT_S` такт не срывают и решение не меняют: предупреждение
в журнал и повтор не раньше `RETRY_AFTER`. Строки старше `KEEP` удаляет та же запись."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import delete

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_broker_scale import OfficeBrokerScaleLogRow

if TYPE_CHECKING:
    from vera_shared.office.executors.broker_scale_host import HostView
    from vera_shared.office.executors.broker_scale_plan import ScalePlan

log = logging.getLogger(__name__)

#: без смены решения строка пишется не реже этого
WRITE_EVERY = timedelta(minutes=15)
#: столько хранятся строки
KEEP = timedelta(days=30)
#: после сбоя записи следующая попытка не раньше этого
RETRY_AFTER = timedelta(minutes=1)
#: запись дольше этого обрывается: такт прогонов её не ждёт
WRITE_TIMEOUT_S = 3.0
#: столько незаписанных строк ждут базы, старшие отбрасываются
MAX_PENDING = 200


@dataclass(frozen=True)
class ScaleRecord:
    at: datetime
    mode: str
    principal: str
    n_limit: int
    new_runs: int
    known: bool
    reasons: tuple[str, ...]
    mem_available_mb: float | None = None
    swap_used_mb: float | None = None
    swap_total_mb: float | None = None
    left_5h: float | None = None
    left_week: float | None = None


def scale_record(at: datetime, mode: str, principal: str, plan: ScalePlan,
                 host: HostView | None, used: dict[str, float]) -> ScaleRecord:
    """used — `QuotaView.used`, процент по окнам; окна нет — остаток неизвестен."""
    def left(window: str) -> float | None:
        return max(0.0, 100.0 - used[window]) if window in used else None

    return ScaleRecord(at, mode, principal, plan.limit, plan.new, plan.known, plan.reasons,
                       host.mem_available_mb if host else None,
                       host.swap_used_mb if host else None,
                       host.swap_total_mb if host else None, left("5h"), left("week"))


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


async def write_scale_records(records: Sequence[ScaleRecord], now: datetime) -> None:
    """Строки одной транзакцией; там же удаляются строки старше KEEP, и только они."""
    row = OfficeBrokerScaleLogRow
    async with get_session() as s:
        s.add_all(row(at=_naive(r.at), mode=r.mode, principal=r.principal, n_limit=r.n_limit,
                      new_runs=r.new_runs, known=r.known, reasons=list(r.reasons),
                      mem_available_mb=r.mem_available_mb, swap_used_mb=r.swap_used_mb,
                      swap_total_mb=r.swap_total_mb, left_5h=r.left_5h, left_week=r.left_week)
                  for r in records)
        await s.execute(delete(row).where(row.at < _naive(now - KEEP)))


Writer = Callable[[Sequence[ScaleRecord], datetime], Awaitable[None]]


class ScaleJournal:
    def __init__(self, writer: Writer = write_scale_records) -> None:
        self._writer = writer
        #: когда у исполнителя последний раз запомнена строка
        self._last: dict[str, datetime] = {}
        self._pending: list[ScaleRecord] = []
        self._retry_at: datetime | None = None

    @property
    def pending(self) -> tuple[ScaleRecord, ...]:
        return tuple(self._pending)

    def due(self, principal: str, at: datetime, *, changed: bool) -> bool:
        last = self._last.get(principal)
        return changed or last is None or at - last >= WRITE_EVERY

    def note(self, record: ScaleRecord) -> None:
        """Запомнить строку до записи. Пока база не пишется, хранятся последние MAX_PENDING."""
        self._last[record.principal] = record.at
        self._pending = [*self._pending, record][-MAX_PENDING:]

    async def flush(self, now: datetime) -> None:
        if not self._pending or (self._retry_at is not None and now < self._retry_at):
            return
        records, self._pending = self._pending, []
        try:
            async with asyncio.timeout(WRITE_TIMEOUT_S):
                await self._writer(records, now)
        except asyncio.CancelledError:  # бот останавливают: строки ждут следующей записи
            self._pending = [*records, *self._pending][-MAX_PENDING:]
            raise
        except Exception as exc:  # запись — справка, такт прогонов важнее
            self._retry_at = now + RETRY_AFTER
            self._pending = [*records, *self._pending][-MAX_PENDING:]
            log.warning("broker scale: log not written (%s)", type(exc).__name__)
            return
        self._retry_at = None
