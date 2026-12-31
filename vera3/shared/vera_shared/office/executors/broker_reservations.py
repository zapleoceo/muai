"""Резерв прогонов серверных исполнителей: кто уже занял сервер и учётку подписки.

Отдельной таблицы нет. Резерв — то, что Офис и так пишет о карточке: живая аренда `broker-*`
(появляется в транзакции accept или самоподбора) и незакрытый след прогона (broker_marks).
Отсюда всё остальное:

- отказ, итог и сбой освобождают место сами: аренда отпущена, след закрыт;
- после рестарта и аварии резерв читается из базы. Аренда могла кончиться, а прогон у брокера
  идти, поэтому место держит и один след, пока прогон не сверен исполнителем или владельцем.

`admission` пускает к допуску по одному на весь сервер: посчитать занятое, решить, взять аренду.
Следующий увидит эту аренду в базе. Очередь держит advisory-блокировка Postgres, поэтому правило
верно и для двух процессов; вне Postgres (SQLite в тестах) — только внутри процесса."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.batches import batch_mode
from vera_shared.office.executors.broker_marks import (
    BROKER_PREFIX,
    CHECKED,
    last_open,
    mark_state,
    open_mark,
    submitter_of,
)
from vera_shared.timeutil import utc_naive_now

#: постоянный ключ advisory-блокировки допуска прогонов, уникальный в БД. Внутри допуска accept в
#: другой сессии ждёт file_barrier.LOCK_KEY: с одним ключом на двоих он ждал бы сам себя
ADMISSION_LOCK_KEY = 7_365_020_403
#: закрытую карточку помним столько: её прогон у брокера не длиннее часа
CLOSED_CARD = timedelta(days=1)

#: комната и номер карточки
CardKey = tuple[str, str]


@dataclass(frozen=True)
class Load:
    """Занятое по базе. Прогон записан на того, чья учётка его ставила."""
    #: принципал каждого резерва
    held: tuple[str, ...] = ()
    #: недавние концы прогонов: принципал и время
    finished: tuple[tuple[str, datetime], ...] = ()
    #: у кого есть свободная карточка с незакрытым прогоном: его надо довести
    resumable: frozenset[str] = frozenset()
    #: карточка → принципал её резерва
    cards: dict[CardKey, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Admission:
    """fresh — есть место новому прогону. again — карточки, которые свой резерв уже держат и чей
    прогон есть место поставить заново; None — любые."""
    fresh: bool
    again: frozenset[CardKey] | None

    def resubmits(self, room: str, task_id: str) -> bool:
        return self.again is None or (room, task_id) in self.again

    def admits(self, mark: RoomTaskEventRow | None) -> bool:
        """Прогон с известным номером доводится всегда: он уже есть и места не прибавит."""
        if mark is None:
            return self.fresh
        return self.resubmits(mark.room, mark.task_id) or bool(
            (mark.data or {})["broker_run"].get("run_id"))


#: расчёт выключен: решают только `/n` и ёмкость брокера, как раньше
UNGATED = Admission(True, None)
NO_ROOM_LEFT = Admission(False, frozenset())


async def read_load(finished_since: datetime) -> Load:
    """`load_in` в своей сессии."""
    async with get_session() as s:
        return await load_in(s, finished_since)


async def load_in(s: AsyncSession, finished_since: datetime) -> Load:
    """Одним чтением: аренды `broker-*`, незакрытые следы и концы прогонов после finished_since."""
    task, ev, now = RoomTaskRow, RoomTaskEventRow, utc_naive_now()
    since = finished_since.astimezone(UTC).replace(tzinfo=None)
    leases = (await s.execute(select(task.room, task.task_id, task.lease_holder).where(
        task.lease_holder.startswith(BROKER_PREFIX), task.lease_until > now))).all()
    marks = (await s.execute(select(ev, task.status, task.lease_until).join(
        task, (task.room == ev.room) & (task.task_id == ev.task_id)).where(
        or_(task.status.not_in(("done", "cancelled")), task.updated_at >= now - CLOSED_CARD),
        last_open(ev)))).all()
    ended = list(await s.scalars(select(ev).where(
        ev.kind == "progress", ev.at > since, mark_state(ev).in_(("settled", CHECKED)))))
    held: dict[CardKey, str] = {(room, task_id): holder for room, task_id, holder in leases}
    resumable = set()
    for mark, status, lease_until in marks:
        owner = submitter_of(mark) or ""
        held[mark.room, mark.task_id] = owner
        if status == "open" and (lease_until is None or lease_until <= now):
            resumable.add(owner)
    return Load(tuple(held.values()),
                tuple((submitter_of(mark) or "", mark.at.replace(tzinfo=UTC)) for mark in ended),
                frozenset(resumable), held)


async def offered_mark(executor_id: str, offer_id: str) -> RoomTaskEventRow | None:
    """След незакрытого прогона у карточки офера. Саму карточку до accept не читаем (#8939)."""
    async with get_session() as s:
        where = (await s.execute(select(OfficeOfferRow.room, OfficeOfferRow.task_id).where(
            OfficeOfferRow.offer_id == offer_id,
            OfficeOfferRow.executor_id == executor_id))).one_or_none()
        return await open_mark(s, *where) if where is not None else None


@dataclass
class _Turn:
    """A child task keeps the context of its parent, but not the lock: it is over for both at the same time."""
    held: bool = True


#: this task is inside `one_at_a_time`, whose session keeps the lock
_admitted: ContextVar[_Turn | None] = ContextVar("broker_admitted", default=None)


async def take_turn(s: AsyncSession, *, always: bool = False) -> None:
    """The same queue for whoever counts the quota of a subscription and leases a card in one transaction.

    The very first thing in it, before `file_barrier.enter`: the admission waits for the file barrier too, so
    the reverse order would be a deadlock. Inside the admission the lock is already ours in another session.
    always: the caller counts the runs of a model, so it queues without batches too."""
    turn = _admitted.get()
    if (always or batch_mode() == "on") and not (turn and turn.held):
        await _lock(s)


async def _lock(s: AsyncSession) -> None:
    if s.get_bind().dialect.name == "postgresql":
        await s.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": ADMISSION_LOCK_KEY})


@asynccontextmanager
async def one_at_a_time() -> AsyncIterator[None]:
    """Очередь допуска между процессами; отпускается вместе с транзакцией."""
    async with get_session() as s:
        await _lock(s)
        turn = _Turn()
        _admitted.set(turn)
        try:
            yield
        finally:
            turn.held = False
            _admitted.set(None)
