"""План и архивирование устаревших регистраций исполнителей. Ничего не удаляется.

Строка экземпляра (`room_lease_instances`), запись реестра, карточки, события и аудит остаются.
Архив — серверная отметка `_archived` в client_info: экземпляр скрыт из списка по умолчанию, его handle
умирает (epoch +1, новый секрет), запись реестра становится `offline`.

Кандидат в архив — только подтверждённо неживой экземпляр:
* нет живой аренды (ни своей, ни взятой под его session без instance);
* не `disabled` (это решение владельца);
* нет пульса дольше `archive_after` (по экземпляру и записи реестра текущей эпохи),
  а у отозванного владельцем (без имени и session) — дольше PULSE_TTL.

Имя освобождается, только если у сессии нет ключа самовосстановления. С ключом session остаётся
закреплённой за экземпляром: вернуть её может только держатель ключа (room_executor_register с recovery),
освободить — владелец в Пульте. Так имя с правами (DOT) не достаётся другой сессии той же учётки.
"""
from __future__ import annotations

import hashlib
import secrets
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.pm_presence import PULSE_TTL_S
from vera_shared.room.lease_instances import ARCHIVED_KEY, RECOVERY_KEY, SESSION_KEY, lock_names
from vera_shared.timeutil import utc_naive_now

AUDIT = "registration_archived"
ARCHIVE_AFTER = timedelta(days=7)
BATCH = 50

KEEP_ARCHIVED = "archived"
KEEP_LEASE = "live_lease"
KEEP_DISABLED = "disabled"
KEEP_RECENT = "recent"
ARCHIVE_REVOKED = "revoked"
ARCHIVE_SUPERSEDED = "superseded"
ARCHIVE_EXPIRED = "expired"
ARCHIVE_REASONS = (ARCHIVE_REVOKED, ARCHIVE_SUPERSEDED, ARCHIVE_EXPIRED)


def archived(info: dict[str, Any] | None) -> bool:
    return isinstance((info or {}).get(ARCHIVED_KEY), dict)


def identity_key(principal: str, info: dict[str, Any] | None, label: str | None) -> str:
    """Устойчивая подпись для агрегации: session, иначе имя. Только для отчёта, не для прав."""
    session = (info or {}).get(SESSION_KEY)
    if isinstance(session, str) and session:
        return f"{principal}/session:{session.casefold()}"
    if label and label.strip():
        return f"{principal}/label:{' '.join(label.casefold().split())}"
    return f"{principal}/unnamed"


@dataclass
class Decision:
    instance_id: str
    principal: str
    epoch: int
    identity: str
    decision: str  # keep:<причина> | archive:<причина>
    last_pulse: datetime
    frees_name: bool = False

    @property
    def to_archive(self) -> bool:
        return self.decision.startswith("archive:")


@dataclass
class Plan:
    generated_at: datetime
    archive_after_s: int
    total: int = 0
    decisions: list[Decision] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        by_decision = Counter(d.decision for d in self.decisions)
        by_principal: dict[str, Counter] = defaultdict(Counter)
        identities: dict[str, Counter] = defaultdict(Counter)
        for d in self.decisions:
            by_principal[d.principal]["archive" if d.to_archive else "keep"] += 1
            identities[d.identity]["archive" if d.to_archive else "keep"] += 1
        duplicated = {key: dict(c) for key, c in identities.items() if sum(c.values()) > 1}
        to_archive = sum(d.to_archive for d in self.decisions)
        return {
            "generated_at": self.generated_at.isoformat(), "archive_after_s": self.archive_after_s,
            "total": self.total, "to_archive": to_archive, "remain": self.total - to_archive,
            "frees_names": sum(d.frees_name for d in self.decisions if d.to_archive),
            "by_decision": dict(sorted(by_decision.items())),
            "by_principal": {p: dict(c) for p, c in sorted(by_principal.items())},
            "identities": len(identities), "duplicated_identities": len(duplicated),
            "duplicates_top": dict(sorted(duplicated.items(), key=lambda kv: -sum(kv[1].values()))[:20]),
        }

    def rows(self) -> list[dict[str, Any]]:
        """Без handle и секретов: публичный instance_id, эпоха, решение."""
        return [{**asdict(d), "last_pulse": d.last_pulse.isoformat()} for d in self.decisions]


async def _live_leases(s: AsyncSession, now: datetime) -> tuple[set[str], set[tuple[str, str]]]:
    by_instance: set[str] = set()
    by_session: set[tuple[str, str]] = set()
    for holder, instance, session in await s.execute(
            select(Task.lease_holder, Task.holder_instance, Task.holder_session).where(Task.lease_until > now)):
        if instance:
            by_instance.add(instance)
        if holder and session:
            by_session.add((holder, session.casefold()))
    return by_instance, by_session


def _decide(row: Instance, reg: Reg | None, now: datetime, archive_after: timedelta,
            leases: tuple[set[str], set[tuple[str, str]]], newest: dict[str, datetime]) -> Decision:
    info = row.client_info or {}
    session = info.get(SESSION_KEY) if isinstance(info.get(SESSION_KEY), str) else None
    current = reg is not None and reg.epoch == row.epoch and reg.principal == row.principal
    pulse = max(row.last_seen_at, reg.last_seen_at) if current and reg.last_seen_at else row.last_seen_at
    key = identity_key(row.principal, info, row.label)
    frees = not isinstance(info.get(RECOVERY_KEY), dict) and bool(session or row.label)

    def out(decision: str) -> Decision:
        return Decision(row.instance_id, row.principal, row.epoch, key, decision, pulse,
                        frees and decision.startswith("archive:"))

    by_instance, by_session = leases
    if archived(info):
        return out(f"keep:{KEEP_ARCHIVED}")
    if row.instance_id in by_instance or (session and (row.principal, session.casefold()) in by_session):
        return out(f"keep:{KEEP_LEASE}")
    if reg is not None and reg.status == "disabled":
        return out(f"keep:{KEEP_DISABLED}")
    revoked = not session and not row.label
    if revoked and pulse < now - timedelta(seconds=PULSE_TTL_S):
        return out(f"archive:{ARCHIVE_REVOKED}")
    if pulse >= now - archive_after:
        return out(f"keep:{KEEP_RECENT}")
    if newest.get(key, pulse) > pulse:
        return out(f"archive:{ARCHIVE_SUPERSEDED}")
    return out(f"archive:{ARCHIVE_EXPIRED}")


async def build_plan(s: AsyncSession, now: datetime | None = None, *,
                     archive_after: timedelta = ARCHIVE_AFTER) -> Plan:
    """Только чтение. Решения по каждому экземпляру и агрегация для владельца."""
    now = now or utc_naive_now()
    rows = list(await s.execute(select(Instance, Reg).outerjoin(Reg, Reg.executor_id == Instance.instance_id)
                                .order_by(Instance.created_at, Instance.instance_id)))
    leases = await _live_leases(s, now)
    newest: dict[str, datetime] = {}
    for row, _reg in rows:
        if not archived(row.client_info):
            key = identity_key(row.principal, row.client_info, row.label)
            newest[key] = max(newest.get(key, row.last_seen_at), row.last_seen_at)
    plan = Plan(generated_at=now, archive_after_s=int(archive_after.total_seconds()), total=len(rows))
    plan.decisions = [_decide(row, reg, now, archive_after, leases, newest) for row, reg in rows]
    return plan


async def _archive_one(ident: str, epoch: int, reason: str, archive_after: timedelta, by: str) -> bool:
    """Одна транзакция на экземпляр. Решение перепроверяется под блокировкой строки и имён."""
    async with get_session() as s:
        row = await s.scalar(select(Instance).where(Instance.instance_id == ident).with_for_update()
                             .execution_options(populate_existing=True))
        if row is None or row.epoch != epoch or archived(row.client_info):
            return False
        info = dict(row.client_info or {})
        session = info.get(SESSION_KEY) if isinstance(info.get(SESSION_KEY), str) else None
        await lock_names(s, row.principal, session, row.label)
        now = utc_naive_now()
        reg = await s.get(Reg, ident, with_for_update=True)
        # Свежая проверка: за время плана сессия могла вернуться или взять аренду.
        plan_now = await _recheck(s, row, reg, now, archive_after)
        if not plan_now.to_archive:
            return False
        keeps_name = isinstance(info.get(RECOVERY_KEY), dict)
        if not keeps_name:
            info.pop(SESSION_KEY, None)
        info[ARCHIVED_KEY] = {"at": now.isoformat(), "reason": reason, "epoch": epoch}
        changed = await s.execute(update(Instance).where(Instance.instance_id == ident, Instance.epoch == epoch)
                                  .values(client_info=info, label=row.label if keeps_name else None,
                                          epoch=epoch + 1,
                                          secret_sha256=hashlib.sha256(secrets.token_bytes(32)).hexdigest())
                                  .execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            await s.rollback()
            return False
        if reg is not None:
            reg.epoch, reg.ready_until = epoch + 1, None
            if reg.status != "disabled":
                reg.status = "offline"
        s.add(Item(kind=AUDIT, id=f"{ident}:{epoch}", body={
            "at": now.isoformat(), "by": by, "instance_id": ident, "epoch": epoch, "principal": row.principal,
            "reason": reason, "session": session, "label": row.label, "name_freed": not keeps_name}))
        await s.commit()
    return True


async def _recheck(s: AsyncSession, row: Instance, reg: Reg | None, now: datetime,
                   archive_after: timedelta) -> Decision:
    leases = await _live_leases(s, now)
    key = identity_key(row.principal, row.client_info, row.label)
    newest: dict[str, datetime] = {}
    for other in await s.scalars(select(Instance).where(Instance.principal == row.principal)):
        if not archived(other.client_info) and identity_key(other.principal, other.client_info, other.label) == key:
            newest[key] = max(newest.get(key, other.last_seen_at), other.last_seen_at)
    return _decide(row, reg, now, archive_after, leases, newest)


async def archive_expired(*, archive_after: timedelta = ARCHIVE_AFTER, limit: int = BATCH,
                          by: str = "cleanup") -> dict[str, Any]:
    """Архивирует не больше limit кандидатов плана. Повторный проход продолжит с оставшимися."""
    async with get_session() as s:
        plan = await build_plan(s, archive_after=archive_after)
    done: Counter = Counter()
    skipped = 0
    for d in [d for d in plan.decisions if d.to_archive][:max(0, limit)]:
        reason = d.decision.split(":", 1)[1]
        if await _archive_one(d.instance_id, d.epoch, reason, archive_after, by):
            done[reason] += 1
        else:
            skipped += 1
    return {"archived": sum(done.values()), "by_reason": dict(done), "skipped": skipped,
            "candidates": sum(d.to_archive for d in plan.decisions)}
