"""План и архив неактивных регистраций исполнителей. Ничего не удаляется.

Архив — серверная отметка `_archived` в client_info, она убирает запись только из списка по умолчанию.
Отметка действует, пока экземпляр молчит: вызов инструмента комнаты с его handle возвращает запись. Кого
держит аренда, карточка, передача или офер, тот виден и с отметкой. Handle, epoch, имя и session архив
не меняет: имя с правами (DOT) не достаётся другой сессии, а владелец по-прежнему может его освободить.

В архив уходит экземпляр без живой аренды, незакрытой карточки, ожидающей передачи и офера:
* `revoked` — владелец освободил его имя, вход по нему невозможен;
* `superseded` — молчит дольше SUPERSEDED_AFTER, и под тем же именем есть запись новее;
* `expired` — молчит дольше EXPIRED_AFTER.
Запись `disabled` остаётся: это решение владельца.
"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.control import REGISTRATION_ARCHIVE, get_int_setting
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.live_signal import last_heard
from vera_shared.office.pm_presence import ARCHIVED_KEY, is_archived
from vera_shared.room.lease_instances import NAME_FREED, SESSION_KEY
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
AUDIT = "registration_archived"
SUPERSEDED_AFTER = timedelta(hours=1)  # два пропущенных отчёта (pm_presence.REPORT_INTERVAL)
EXPIRED_AFTER = timedelta(days=1)
BATCH = 50
FIRST_BATCH = ("registration_archive_batch", "first")  # отчёт проверочной пачки, она бывает одна
UNKNOWN = "неизвестно"
PROTECTED = ("live_lease", "open_card", "pending_handoff", "pending_offer")
FINAL = ("done", "cancelled")


@dataclass(frozen=True)
class Decision:
    instance_id: str
    principal: str
    epoch: int
    identity: str | None
    decision: str  # keep:<причина> | archive:<причина>
    last_pulse: datetime

    @property
    def to_archive(self) -> bool:
        return self.decision.startswith("archive:")

    @property
    def listed(self) -> bool:
        return self.decision.startswith("keep:") and self.decision != "keep:archived"


def _identity(row: Instance) -> str | None:
    """Подпись для поиска дублей: session, иначе имя. Прав она не даёт."""
    session = (row.client_info or {}).get(SESSION_KEY)
    if session:
        return f"{row.principal}/session:{str(session).casefold()}"
    label = " ".join((row.label or "").casefold().split())
    return f"{row.principal}/label:{label}" if label else None


async def obligations(s: AsyncSession, now: datetime) -> dict[tuple[str, ...], str]:
    """Кого держит работа: экземпляр, session или вся учётка.

    Учётку держит передача без названной session и карточка, где ответственной названа она сама, если карточку
    никто не держит живой арендой: взять её может любая session этой учётки (task_queue._delivery_reserved)."""
    held: dict[tuple[str, ...], str] = {}
    tasks = list(await s.execute(select(
        Task.holder_instance, Task.holder_session, Task.responsible, Task.pending_handoff_to, Task.lease_until)
        .where(or_(Task.status.not_in(FINAL), Task.lease_until > now))))
    # Живая аренда названа первой, если держит и она, и другая карточка.
    for instance, session, responsible, handoff, until in sorted(
            tasks, key=lambda t: not (t.lease_until and t.lease_until > now)):
        why = "live_lease" if until and until > now else "open_card"
        if instance:
            held.setdefault(("instance", instance), why)
        for name in (session, responsible):
            if name:
                held.setdefault(("session", name.casefold()), why if name == session else "open_card")
        if handoff:
            held.setdefault(("principal", handoff.casefold()), "pending_handoff")
        if responsible and why == "open_card":
            held.setdefault(("principal", responsible.casefold()), why)
    for instance in await s.scalars(select(Offer.executor_id).where(Offer.state == "sent", Offer.expires_at > now)):
        held.setdefault(("instance", instance), "pending_offer")
    return held


def held_by(held: dict[tuple[str, ...], str], instance_id: str, info: dict[str, Any] | None,
            principal: str) -> str | None:
    session = str((info or {}).get(SESSION_KEY) or "").casefold()
    return next((held[key] for key in (("instance", instance_id), ("session", session), ("principal", principal.casefold()))
                 if key in held), None)


async def build_plan(s: AsyncSession, now: datetime | None = None) -> list[Decision]:
    """Только чтение: решение по каждому экземпляру."""
    now = now or utc_naive_now()
    rows = [(row, reg, last_heard(row.client_info, max(row.last_seen_at, reg.last_seen_at)
                                  if reg and reg.epoch == row.epoch else row.last_seen_at))
            for row, reg in await s.execute(
                select(Instance, Reg).outerjoin(Reg, Reg.executor_id == Instance.instance_id)
                .order_by(Instance.last_seen_at, Instance.instance_id).execution_options(populate_existing=True))]
    held = await obligations(s, now)
    freed = {(body["instance_id"], body["epoch"] + 1)
             for body in await s.scalars(select(Item.body).where(Item.kind == NAME_FREED))}
    newest: dict[str, datetime] = {}
    for row, _reg, pulse in rows:
        if key := _identity(row):
            newest[key] = max(newest.get(key, pulse), pulse)

    def decide(row: Instance, reg: Reg | None, pulse: datetime) -> str:
        if why := held_by(held, row.instance_id, row.client_info, row.principal):
            return f"keep:{why}"
        if reg is not None and reg.status == "disabled":
            return "keep:disabled"
        if is_archived(row.client_info, pulse):
            return "keep:archived"
        if (row.instance_id, row.epoch) in freed:
            return "archive:revoked"
        silence = now - pulse
        if silence > SUPERSEDED_AFTER and newest.get(_identity(row) or "", pulse) > pulse:
            return "archive:superseded"
        return "archive:expired" if silence > EXPIRED_AFTER else "keep:recent"

    return [Decision(row.instance_id, row.principal, row.epoch, _identity(row), decide(row, reg, pulse), pulse)
            for row, reg, pulse in rows]


def plan_summary(plan: list[Decision]) -> dict[str, Any]:
    by_principal: dict[str, Counter[str]] = defaultdict(Counter)
    for d in plan:
        by_principal[d.principal][d.decision] += 1
    counts = Counter(d.decision for d in plan)
    return {"protected": {why: counts[f"keep:{why}"] for why in PROTECTED},
            "total": len(plan), "to_archive": sum(d.to_archive for d in plan), "listed": sum(d.listed for d in plan),
            "by_decision": dict(sorted(counts.items())),
            "by_principal": {name: dict(sorted(found.items())) for name, found in sorted(by_principal.items())}}


async def source_gap(s: AsyncSession, now: datetime) -> str | None:
    """Почему по базе нельзя сказать, кто защищён. Пока причина есть, счётчики неизвестны и архив стоит.

    no_data — нет регистраций или карточек. stale_data — за EXPIRED_AFTER никто не отметился или не менялась
    ни одна карточка. partial_data — карточку держит экземпляр, которого нет в реестре, или живая аренда без имени."""
    pulse = await s.scalar(select(func.max(Instance.last_seen_at)))
    moved = await s.scalar(select(func.max(Task.updated_at)))
    if pulse is None or moved is None:
        return "no_data"
    if min(pulse, moved) < now - EXPIRED_AFTER:
        return "stale_data"
    known = select(Instance.instance_id).where(Instance.instance_id == Task.holder_instance).exists()
    lost = await s.scalar(select(func.count()).select_from(Task).where(
        or_(Task.status.not_in(FINAL), Task.lease_until > now),
        or_(and_(Task.holder_instance.is_not(None), ~known),
            and_(Task.lease_until > now, Task.lease_holder.is_not(None), Task.holder_instance.is_(None),
                 Task.holder_session.is_(None)))))
    return "partial_data" if lost else None


async def cleanup_report(s: AsyncSession) -> tuple[dict[str, Any], list[Decision]]:
    """Только чтение: сводка плана. Без надёжных данных вместо чисел стоит UNKNOWN, а не ноль."""
    try:
        now = utc_naive_now()
        gap = await source_gap(s, now)
        plan = [] if gap else await build_plan(s, now)
    except (SQLAlchemyError, OSError):
        gap, plan = "source_error", []
    if gap:
        return {"unknown": gap, "protected": dict.fromkeys(PROTECTED, UNKNOWN), "total": UNKNOWN,
                "to_archive": UNKNOWN, "listed": UNKNOWN}, []
    return {**plan_summary(plan), "first_batch": await first_batch_readback(s, plan)}, plan


async def first_batch_readback(s: AsyncSession, plan: list[Decision]) -> dict[str, Any] | None:
    """Только чтение: отчёт проверочной пачки и что с её записями сейчас."""
    batch = await s.get(Item, FIRST_BATCH)
    if batch is None:
        return None
    now = {d.instance_id: d.decision for d in plan}
    found = Counter(now.get(ident, "missing") for ident in batch.body["instances"])
    return {**{k: v for k, v in batch.body.items() if k != "instances"}, "now": dict(sorted(found.items()))}


async def cleanup_step() -> dict[str, int]:
    """Проход сторожа по настройке: выключен, одна проверочная пачка или пачка в час после неё."""
    mode = await get_int_setting(REGISTRATION_ARCHIVE, 0)
    if mode not in (1, 2):
        return {}
    async with get_session() as s:
        checked = await s.get(Item, FIRST_BATCH) is not None
    if checked is not (mode == 2):
        return {}
    return await archive_inactive(first=mode == 1)


async def archive_inactive(limit: int = BATCH, *, first: bool = False) -> dict[str, int]:
    """Одна пачка в одной транзакции. Решение повторяется, когда строки уже заблокированы.
    first записывает отчёт с постоянным ключом: вторая проверочная пачка нарушит его и откатится.

    Обращение экземпляра блокирует его строку, поэтому занятая строка пропускается до следующего прохода."""
    async with get_session() as s:
        candidates = [d.instance_id for d in await build_plan(s) if d.to_archive][:limit]
        if not candidates:
            return {}
        rows = {row.instance_id: row for row in await s.scalars(
            select(Instance).where(Instance.instance_id.in_(candidates)).order_by(Instance.instance_id)
            .with_for_update(skip_locked=True).execution_options(populate_existing=True))}
        now = utc_naive_now()
        if gap := await source_gap(s, now):
            log.warning("registrations are not archived: %s", gap)
            return {}
        done: Counter[str] = Counter()
        archived: list[str] = []
        plan = await build_plan(s, now)
        for d in plan:
            row = rows.get(d.instance_id)
            if row is None or not d.to_archive:
                continue
            reason = d.decision.removeprefix("archive:")
            info = row.client_info or {}
            row.client_info = {**info, ARCHIVED_KEY: {"at": now.isoformat(), "reason": reason}}
            s.add(Item(kind=AUDIT, id=f"{d.instance_id}:{now:%Y%m%d%H%M%S%f}", body={
                "at": now.isoformat(), "by": "watchdog", "instance_id": d.instance_id, "epoch": d.epoch,
                "principal": d.principal, "reason": reason, "last_pulse": d.last_pulse.isoformat(),
                "session": info.get(SESSION_KEY), "label": row.label}))
            done[reason] += 1
            archived.append(d.instance_id)
        if first and archived:
            before = plan_summary(plan)
            s.add(Item(kind=FIRST_BATCH[0], id=FIRST_BATCH[1], body={
                "at": now.isoformat(), "archived": dict(done), "protected_before": before["protected"],
                "candidates_before": before["to_archive"], "instances": archived}))
        await s.commit()
    return dict(done)
