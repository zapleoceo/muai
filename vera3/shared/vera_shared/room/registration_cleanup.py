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

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.pm_presence import ARCHIVED_KEY, is_archived
from vera_shared.room.lease_instances import NAME_FREED, SESSION_KEY
from vera_shared.timeutil import utc_naive_now

AUDIT = "registration_archived"
SUPERSEDED_AFTER = timedelta(hours=1)  # два пропущенных отчёта (pm_presence.REPORT_INTERVAL)
EXPIRED_AFTER = timedelta(days=1)
BATCH = 50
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
    """Кого держит работа: экземпляр, session или вся учётка, если адресат передачи внутри неё не назван."""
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
            held.setdefault(("principal", handoff), "pending_handoff")
    for instance in await s.scalars(select(Offer.executor_id).where(Offer.state == "sent", Offer.expires_at > now)):
        held.setdefault(("instance", instance), "pending_offer")
    return held


def held_by(held: dict[tuple[str, ...], str], instance_id: str, info: dict[str, Any] | None,
            principal: str) -> str | None:
    session = str((info or {}).get(SESSION_KEY) or "").casefold()
    return next((held[key] for key in (("instance", instance_id), ("session", session), ("principal", principal))
                 if key in held), None)


async def build_plan(s: AsyncSession, now: datetime | None = None) -> list[Decision]:
    """Только чтение: решение по каждому экземпляру."""
    now = now or utc_naive_now()
    rows = [(row, reg, max(row.last_seen_at, reg.last_seen_at) if reg and reg.epoch == row.epoch else row.last_seen_at)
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
    return {"total": len(plan), "to_archive": sum(d.to_archive for d in plan), "listed": sum(d.listed for d in plan),
            "by_decision": dict(sorted(Counter(d.decision for d in plan).items())),
            "by_principal": {name: dict(sorted(found.items())) for name, found in sorted(by_principal.items())}}


async def archive_inactive(limit: int = BATCH) -> dict[str, int]:
    """Одна пачка в одной транзакции. Решение повторяется, когда строки уже заблокированы.

    Обращение экземпляра блокирует его строку, поэтому занятая строка пропускается до следующего прохода."""
    async with get_session() as s:
        candidates = [d.instance_id for d in await build_plan(s) if d.to_archive][:limit]
        if not candidates:
            return {}
        rows = {row.instance_id: row for row in await s.scalars(
            select(Instance).where(Instance.instance_id.in_(candidates)).order_by(Instance.instance_id)
            .with_for_update(skip_locked=True).execution_options(populate_existing=True))}
        now = utc_naive_now()
        done: Counter[str] = Counter()
        for d in await build_plan(s, now):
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
        await s.commit()
    return dict(done)
