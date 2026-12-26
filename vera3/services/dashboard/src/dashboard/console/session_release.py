"""The owner frees the name of a session whose handle is lost.

Lives in the dashboard on purpose: the MCP service has no code for it, and the pult MCP is refused. A session
name can carry rights (DOT opens personal cards, see pm_models.private_recipient), so no agent may free one."""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import live_signal
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.room.lease_keys import SESSION_KEY
from vera_shared.room.lease_names import NAME_FREED, lock_names
from vera_shared.room.lease_recovery import revoke_key
from vera_shared.timeutil import utc_naive_now

from dashboard.console import session
from dashboard.console.actions import require_same_origin
from dashboard.console.registrations import registration_reference

AUDIT = NAME_FREED
_GONE = "Регистрация изменилась или имя уже освобождено. Обновите данные."


def owner_only() -> None:
    """Second barrier: the operation is also absent from pult_operations."""
    if VIA_MCP.get():
        raise HTTPException(403, "Освободить имя сессии может только владелец в Пульте")


router = APIRouter(prefix="/console/api", dependencies=[
    Depends(session.require_console), Depends(require_same_origin), Depends(owner_only)])


class Release(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reference: str = Field(pattern=r"^[0-9a-f]{10}$")
    confirmed: StrictBool
    live_lease_confirmed: StrictBool = False


async def _live_leases(db: AsyncSession, row: Instance, name: str | None, now: datetime) -> list[Task]:
    """Leases of this instance, and those taken under its session name without an instance."""
    held = await db.scalars(select(Task).where(Task.lease_holder == row.principal, Task.lease_until > now))
    return [task for task in held if task.holder_instance == row.instance_id
            or not task.holder_instance and name and (task.holder_session or "").casefold() == name.casefold()]


async def free_session(reference: str, *, live_lease_confirmed: bool = False, by: str = "owner") -> dict[str, Any]:
    """Take the names off the instance and kill its handle. Leases are neither moved nor released."""
    async with get_session() as db:
        # The reference names one epoch, so a session that came back meanwhile is not touched.
        found = [(ident, epoch) for ident, epoch in await db.execute(select(Instance.instance_id, Instance.epoch))
                 if registration_reference(ident, epoch) == reference]
        if len(found) != 1:
            raise HTTPException(409, _GONE)
        ident, epoch = found[0]
        # The row first, then the names: the same order as a resume.
        row = await db.scalar(select(Instance).where(Instance.instance_id == ident)
                              .with_for_update().execution_options(populate_existing=True))
        if row is None or row.epoch != epoch:
            raise HTTPException(409, _GONE)
        info = dict(row.client_info or {})
        info.pop(live_signal.KEY, None)
        name, label = info.pop(SESSION_KEY, None), row.label
        if not name and not label:
            raise HTTPException(409, _GONE)
        await lock_names(db, row.principal, name, label)
        now = utc_naive_now()
        leases = await _live_leases(db, row, name, now)
        if leases and not live_lease_confirmed:
            until = max(task.lease_until for task in leases if task.lease_until)
            raise HTTPException(409, f"Сессия держит задачи: {len(leases)}. Аренда действует до {until:%d.%m %H:%M} UTC. "
                                     "Дождитесь срока или подтвердите освобождение отдельно.")
        recovery_revoked = await revoke_key(db, info)
        changed = await db.execute(update(Instance).where(
            Instance.instance_id == ident, Instance.epoch == epoch).values(
                client_info=info, label=None, epoch=epoch + 1,
                secret_sha256=hashlib.sha256(secrets.token_bytes(32)).hexdigest()
            ).execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            raise HTTPException(409, _GONE)
        reg = await db.get(Reg, ident, with_for_update=True)
        if reg:
            reg.epoch, reg.ready_until = epoch + 1, None
            if reg.status != "disabled":
                reg.status = "offline"
        db.add(Item(kind=AUDIT, id=f"{ident}:{epoch}", body={
            "at": now.isoformat(), "by": by, "instance_id": ident, "epoch": epoch, "principal": row.principal,
            "session": name, "label": label, "live_lease_confirmed": bool(leases),
            "recovery_revoked": recovery_revoked,
            "leases": [{"room": t.room, "task_id": t.task_id, "until": t.lease_until.isoformat()}
                       for t in leases if t.lease_until]}))
        await db.commit()
    return {"freed": True, "session": name, "leases": len(leases)}


@router.post("/registrations/free-session")
async def free(body: Release) -> dict[str, Any]:
    if not body.confirmed:
        raise HTTPException(400, "Подтвердите освобождение имени")
    return await free_session(body.reference, live_lease_confirmed=body.live_lease_confirmed)


REVOKE_AUDIT = "recovery_revoked"


class Revoke(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reference: str = Field(pattern=r"^[0-9a-f]{10}$")
    confirmed: StrictBool


async def revoke_recovery(reference: str, *, by: str = "owner") -> dict[str, Any]:
    """Withdraw the self-recovery key of one session. The live handle, names and leases stay as they are."""
    async with get_session() as db:
        found = [ident for ident, epoch in await db.execute(select(Instance.instance_id, Instance.epoch))
                 if registration_reference(ident, epoch) == reference]
        if len(found) != 1:
            raise HTTPException(409, _GONE)
        row = await db.scalar(select(Instance).where(Instance.instance_id == found[0])
                              .with_for_update().execution_options(populate_existing=True))
        if row is None or registration_reference(row.instance_id, row.epoch) != reference:
            raise HTTPException(409, _GONE)
        info = dict(row.client_info or {})
        if not await revoke_key(db, info):
            return {"revoked": False}
        row.client_info = info
        now = utc_naive_now()
        db.add(Item(kind=REVOKE_AUDIT, id=f"{row.instance_id}:{row.epoch}:{now:%Y%m%d%H%M%S%f}", body={
            "at": now.isoformat(), "by": by, "instance_id": row.instance_id, "epoch": row.epoch,
            "principal": row.principal, "session": info.get(SESSION_KEY)}))
        await db.commit()
    return {"revoked": True}


@router.post("/registrations/revoke-recovery")
async def revoke(body: Revoke) -> dict[str, Any]:
    if not body.confirmed:
        raise HTTPException(400, "Подтвердите отзыв ключа восстановления")
    return await revoke_recovery(body.reference)
