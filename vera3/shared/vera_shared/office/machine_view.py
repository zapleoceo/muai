"""Сессии одного компьютера для его дежурного: метка, карточка, последний ход."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.live_signal import last_heard
from vera_shared.office.machine_leads import computer_of_row, seen_at, session_name
from vera_shared.office.pm_presence import presence
from vera_shared.room.privacy import may_name

#: Кто молчит дольше и ничего не держит, в обзор не попадает.
RECENT = timedelta(hours=12)


def _card(task: Task) -> dict[str, Any]:
    return {"task_id": task.task_id, "title": task.title, "status": task.status,
            "last_progress_at": task.last_progress_at, "last_progress_text": task.last_progress_text}


def _holds(task: Task, inst: Instance, name: str | None) -> bool:
    if task.lease_holder != inst.principal:
        return False
    return task.holder_instance == inst.instance_id or bool(
        name and (task.holder_session or "").casefold() == name.casefold())


async def newest_by_name(s: AsyncSession, computer: str) -> list[tuple[Instance, Reg | None]]:
    """Один вход на метку, самый свежий: прежние входы той же сессии повторили бы её строку."""
    rows = await s.execute(select(Instance, Reg).outerjoin(
        Reg, (Reg.executor_id == Instance.instance_id) & (Reg.principal == Instance.principal)))
    found: dict[tuple[str, str], tuple[Instance, Reg | None]] = {}
    for inst, reg in sorted(rows, key=lambda row: last_heard(row[0].client_info, seen_at(*row))):
        if computer_of_row(inst, reg) == computer:
            found[(inst.principal, (session_name(inst) or inst.instance_id).casefold())] = (inst, reg)
    return list(reversed(found.values()))


async def sessions(s: AsyncSession, room: str, computer: str, now: datetime) -> list[dict[str, Any]]:
    """Личные карточки видят только те, кто читает личное, см. `privacy`."""
    held: Iterable[Task] = (await s.scalars(select(Task).where(
        Task.room == room, Task.lease_holder.is_not(None), Task.lease_until > now))).all()
    out = []
    for inst, reg in await newest_by_name(s, computer):
        name, heard = session_name(inst), last_heard(inst.client_info, seen_at(inst, reg))
        mine = [task for task in held if _holds(task, inst, name)]
        if not mine and now - heard > RECENT:
            continue
        until = max((task.lease_until for task in mine if task.lease_until), default=None)
        state = presence(inst.client_info or {}, inst.epoch, reg.status if reg else "", seen_at(inst, reg), now,
                         room=room, lease_until=until, work_until=until,
                         server=inst.principal.startswith("broker-")).state
        out.append({"session": name or inst.principal, "principal": inst.principal, "presence": state,
                    "heard": heard, "cards": [_card(task) for task in mine if may_name(task)]})
    return out
