"""Сколько прогонов каждой модели идёт сейчас и какие модели заняты (docs/server-developers.md).

Счёт только по базе: незаконченные прогоны исполнителя и карточки, которые он взял, но ещё не поставил.
Модель взятой карточки лежит в событии `claimed`, поэтому место занято сразу после взятия и переживает перезапуск."""
from __future__ import annotations

from collections import Counter

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_broker_runs import OfficeBrokerRunRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors.broker_config import BrokerWorker
from vera_shared.timeutil import utc_naive_now

#: поле события `claimed` с моделью, под которую взята карточка
CLAIMED_MODEL = "run_model"
CardKey = tuple[str, str]


async def running_in(s: AsyncSession, principal: str, *, but: CardKey | None = None) -> Counter[str]:
    """Модель → число занятых ею мест. but — карточка, которую сейчас ставят: сама себе она не мешает."""
    run, task, ev = OfficeBrokerRunRow, RoomTaskRow, RoomTaskEventRow
    runs = (await s.execute(select(run.room, run.task_id, run.context, run.request).where(
        run.principal == principal, run.finished_at.is_(None)))).all()
    held: dict[CardKey, str | None] = {
        (room, task_id): ((context or {}).get("pick") or {}).get("launched") or (request or {}).get("model")
        for room, task_id, context, request in runs}
    taken = await s.execute(select(task.room, task.task_id, ev.data).join(ev, and_(
        ev.room == task.room, ev.task_id == task.task_id, ev.kind == "claimed",
        ev.fencing_token == task.fencing_token)).where(
        task.lease_holder == principal, task.lease_until > utc_naive_now()))
    for room, task_id, data in taken:
        held.setdefault((room, task_id), (data or {}).get(CLAIMED_MODEL))
    held.pop(but, None)  # type: ignore[arg-type]
    return Counter(model for model in held.values() if model)


async def busy_in(s: AsyncSession, w: BrokerWorker, *, but: CardKey | None = None) -> frozenset[str]:
    if not (limits := w.tight_limits):
        return frozenset()
    running = await running_in(s, w.principal, but=but)
    return frozenset(model for model, limit in limits.items() if running[model] >= limit)


async def busy_models(w: BrokerWorker, room: str, task_id: str) -> frozenset[str]:
    """Занятые модели для карточки, которую исполнитель уже держит."""
    if not w.tight_limits:
        return frozenset()
    async with get_session() as s:
        return await busy_in(s, w, but=(room, task_id))
