"""Есть ли карточке свободная модель: решается до её взятия, чтобы она не ходила из очереди и обратно."""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.executors.broker_config import BrokerWorker
from vera_shared.office.executors.broker_marks import open_mark
from vera_shared.office.executors.broker_model import choose, policy_in
from vera_shared.office.executors.broker_model_limits import busy_in
from vera_shared.office.executors.broker_port import BrokerJobs, BrokerRefused


@dataclass(frozen=True)
class ReadCatalog:
    """Каталог, прочитанный до транзакции: под блокировкой карточки в Брокер не ходим."""
    names: tuple[str, ...] | None

    async def models(self) -> tuple[str, ...]:
        if self.names is None:
            raise BrokerRefused("unavailable")
        return self.names


@dataclass(frozen=True)
class ModelGate:
    worker: BrokerWorker
    catalog: ReadCatalog

    async def reserve(self, s: AsyncSession, task: RoomTaskRow) -> str | None:
        """Модель для этой карточки. ModelsBusy — подходящие заняты, AstraUnavailable — нужной нет.
        None — прогон уже поставлен: его доводят с прежней моделью."""
        if await open_mark(s, task.room, task.task_id) is not None:
            return None
        models, architecture = await policy_in(s, task)
        busy = await busy_in(s, self.worker, but=(task.room, task.task_id))
        return (await choose(self.worker, self.catalog, models, architecture, busy))[0].launched

    async def check_offer(self, executor_id: str, offer_id: str) -> None:
        """То же для карточки офера, до его принятия."""
        offer = OfficeOfferRow
        async with get_session() as s:
            task = await s.scalar(select(RoomTaskRow).join(
                offer, (offer.room == RoomTaskRow.room) & (offer.task_id == RoomTaskRow.task_id)).where(
                offer.offer_id == offer_id, offer.executor_id == executor_id))
            if task is not None:
                await self.reserve(s, task)


async def model_gate(w: BrokerWorker, broker: BrokerJobs) -> ModelGate | None:
    """None — ни у одной модели нет предела ниже общего, и проверять нечего."""
    if not w.tight_limits:
        return None
    try:
        names: tuple[str, ...] | None = await broker.models()
    except BrokerRefused:
        names = None
    return ModelGate(w, ReadCatalog(names))
