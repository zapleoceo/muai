"""Система забывает исполнителя, который давно молчит: его регистрация удаляется, а не копится.

Удаление включает OFFICE_FORGET_SESSIONS: off (по умолчанию), dry_run (только числа в журнал) или on.

Срок один, SILENT_AFTER: от последнего обращения, сообщения в Room или конца последней аренды, что позже. Живая аренда и
неотвеченный офер держат запись. Открытая карточка не держит: она уходит в общую очередь (forgotten_cards.py).
Прежние записи серверного исполнителя (`broker-*`) удаляются, как только его сменила новая и они ничего не держат.
Остаются имена с правами (personal.rights_names) и отключённые владельцем. Вернувшийся регистрируется заново.

Срок выбран по журналу 24.12: ежедневные сессии молчат чуть больше суток, а дольше двух суток молчал и вернулся
один экземпляр из 303.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import and_, delete, exists, func, or_, select, union
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_access import OfficeAccessProbeRow, OfficeAccessResultRow
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_office_registry import (
    OfficeExecutorEventRow,
    OfficeExecutorReportRow,
    OfficeProbeRow,
)
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import personal_keepers
from vera_shared.office.absence import not_writing_since
from vera_shared.office.executors.broker_account_store import ACCOUNT_KEY
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.live_signal import beat_column
from vera_shared.office.pm_presence import PULSE_TTL_S
from vera_shared.room.forgotten_cards import FINAL, count_cards, held_by, return_cards
from vera_shared.room.lease_keys import SESSION_KEY
from vera_shared.room.lease_names import lock_names
from vera_shared.room.personal import rights_names
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
SILENT_AFTER = timedelta(hours=48)
#: два процесса бота при перезапуске могут недолго работать вместе: живую запись соседа не трогаем
REPLACED_AFTER = timedelta(seconds=PULSE_TTL_S)
BATCH = 20
ENV = "OFFICE_FORGET_SESSIONS"
#: всё, что удаляется с записью, в порядке внешних ключей: сначала зависимые
TRACES = tuple((model, model.executor_id) for model in (
    OfficeExecutorEventRow, OfficeExecutorReportRow, OfficeProbeRow, Offer)) + tuple(
    (model, model.instance_id) for model in (OfficeAccessProbeRow, OfficeAccessResultRow)) + (
    (Reg, Reg.executor_id), (Instance, Instance.instance_id))


def forget_mode() -> Literal["off", "dry_run", "on"]:
    """Незнакомое значение равно off: опечатка не должна включить удаление."""
    return flags.mode(ENV)  # type: ignore[return-value]


def _held() -> Any:
    return held_by(Instance.instance_id, Instance.principal,
                   func.lower(Instance.client_info[SESSION_KEY].as_string()))


def _quiet_since(cut: datetime) -> Any:
    return and_(
        Instance.last_seen_at < cut,
        beat_column() < cut.isoformat(),  # программа жива: долгая работа без вызовов Офиса не молчание
        ~exists().where(Reg.executor_id == Instance.instance_id, Reg.last_seen_at >= cut),
        ~exists().where(_held(), Task.lease_until >= cut),
        not_writing_since(cut))  # старый клиент пишет в Room без instance, и время его записи не двигается


def _replaced(now: datetime) -> Any:
    """Прежний запуск серверного исполнителя. По оферам незакрытой карточки считаются его повторы, поэтому
    с ними запись ждёт общего срока. Время замеров учётки сначала должна перенять новая запись."""
    newer, measured = aliased(Instance), Instance.client_info[ACCOUNT_KEY].as_string()
    offered = select(Offer.offer_id).where(
        Offer.executor_id == Instance.instance_id, Offer.room == Task.room, Offer.task_id == Task.task_id
    ).correlate(Task, Instance).exists()
    card = and_(Task.status.not_in(FINAL), or_(Task.holder_instance == Instance.instance_id, offered))
    return and_(Instance.principal.startswith(BROKER_PREFIX), _quiet_since(now - REPLACED_AFTER),
                exists().where(newer.principal == Instance.principal, newer.created_at > Instance.created_at,
                               or_(measured.is_(None), newer.client_info[ACCOUNT_KEY].as_string().is_not(None))),
                ~select(Task.task_id).where(card).correlate(Instance).exists())


def _allowed(now: datetime) -> Any:
    """Живой офер и предложенная другому карточка держат запись, пока на них не ответят."""
    name = func.lower(func.coalesce(Instance.client_info[SESSION_KEY].as_string(), ""))
    return and_(
        name.not_in(sorted(rights_names())),
        ~exists().where(Reg.executor_id == Instance.instance_id, Reg.status == "disabled"),
        ~exists().where(Offer.executor_id == Instance.instance_id, Offer.state == "sent", Offer.expires_at > now),
        ~exists().where(Task.pending_handoff_to.is_not(None), Task.status.not_in(FINAL), _held()))


def forgettable(now: datetime) -> Any:
    """Условие для одной записи: живые, постоянные и отключённые под него не подходят."""
    return and_(_allowed(now), or_(_quiet_since(now - SILENT_AFTER), _replaced(now)))


def candidates(now: datetime, limit: int | None = None) -> Any:
    """Отбор по всей таблице. Два условия идут отдельными запросами: их «или» Postgres считает в разы дольше."""
    row = select(Instance.instance_id, Instance.last_seen_at)
    found = union(row.where(_allowed(now), _quiet_since(now - SILENT_AFTER)),
                  row.where(_allowed(now), _replaced(now))).subquery()
    return select(found.c.instance_id).order_by(found.c.last_seen_at, found.c.instance_id).limit(limit)


async def _forget(s: AsyncSession, ident: str) -> int | None:
    """Удаляет одну запись; число возвращённых карточек или None, если она занята или уже вернулась.

    Замки те же и в том же порядке, что у входа: строка, потом имя. Занятое не ждём, повторит следующий проход."""
    row = await s.scalar(select(Instance).where(Instance.instance_id == ident).with_for_update(skip_locked=True))
    if row is None:
        return None
    await lock_names(s, row.principal, (row.client_info or {}).get(SESSION_KEY), row.label)
    registered = await s.scalar(select(func.count()).where(Reg.executor_id == ident))
    locked = await s.scalar(select(Reg.executor_id).where(Reg.executor_id == ident).with_for_update(skip_locked=True))
    now = utc_naive_now()  # Под замком: обращение, которое успело раньше нас, уже видно.
    if registered and not locked or not await s.scalar(
            select(Instance.instance_id).where(Instance.instance_id == ident, forgettable(now))):
        return None
    cards = await return_cards(s, row, now)
    if cards is None:
        return None
    for model, key in TRACES:
        await s.execute(delete(model).where(key == ident))
    return cards


async def forget_silent(limit: int = BATCH) -> dict[str, int]:
    """Один проход: не больше limit записей, каждая в своей короткой транзакции."""
    async with get_session() as s:
        found = list(await s.scalars(candidates(utc_naive_now(), limit)))
    done = {"sessions": 0, "cards": 0}
    for ident in found:
        try:
            async with get_session() as s:
                cards = await _forget(s, ident)
                if cards is None:
                    await s.rollback()
                    continue
                await s.commit()
        except Exception:
            log.exception("session %s is not forgotten", ident)
            continue
        done["sessions"] += 1
        done["cards"] += cards
    return done if done["sessions"] else {}


async def count_silent() -> dict[str, int]:
    """Что удалили бы все проходы подряд: строк по таблицам, карточек к возврату и сколько записей останется."""
    async with get_session() as s:
        now = utc_naive_now()
        gone = list(await s.scalars(candidates(now)))
        found = {model.__tablename__: await s.scalar(select(func.count()).select_from(model).where(key.in_(gone))) or 0
                 for model, key in TRACES}
        total = await s.scalar(select(func.count()).select_from(Instance)) or 0
        return {**found, "cards": await count_cards(s, gone, now), "kept": total - len(gone)}


async def forget_step() -> dict[str, int]:
    """Проход сторожа по настройке OFFICE_FORGET_SESSIONS."""
    mode = forget_mode()
    if mode == "off":
        return {}
    await personal_keepers.refresh()
    done = await count_silent() if mode == "dry_run" else await forget_silent()
    if done:
        log.info("%s=%s: %s", ENV, mode, done)
    return done
