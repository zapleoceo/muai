"""Порог остатка у облачных подписок (`pick.reserve`).

До старта сессии остаток подписки узнать нечем. Поэтому берётся последний замер сессий, которые эта
подписка запускала, а сессии, сообщившей остаток меньше порога, запущенная карточка не выдаётся."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.cloud_launchers import CLOUD_AGENTS
from vera_shared.office.cloud_marks import KIND
from vera_shared.office.pick import reserve
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.room.task_errors import TaskBusy

#: the longest subscription window: an older measurement says nothing, also one without a reset time
HORIZON = timedelta(days=7)


class ShortQuota(TaskBusy):
    def __init__(self, instance_id: str) -> None:
        super().__init__("quota_reserve: остаток лимита подписки меньше порога, карточка не выдана.")
        self.instance_id = instance_id


async def check_claim(s: AsyncSession, row: Task, agent: str, identity: LeaseIdentity | None,
                      now: datetime) -> None:
    """A card that was launched for a cloud session is an automatic hand-out."""
    if (agent in CLOUD_AGENTS and identity and await s.get(Item, (KIND, row.task_id))
            and await reserve.short(s, identity.instance_id, now)):
        raise ShortQuota(identity.instance_id)


async def remember(room: str, task_id: str, instance_id: str) -> None:
    """The refused session never claims, so the launch mark keeps whose quota was measured."""
    async with get_session() as s:
        mark = await s.get(Item, (KIND, task_id))
        if mark is not None and mark.body["room"] == room:
            mark.body = {**mark.body, "instance": instance_id}
            await s.commit()


async def _sessions(s: AsyncSession, room: str, launcher: str, since: datetime) -> set[str]:
    marks = await s.scalars(select(Item).where(
        Item.kind == KIND, Item.body["room"].as_string() == room,
        Item.body["launcher"].as_string() == launcher, Item.body["at"].as_string() >= since.isoformat()))
    found = set()
    for mark in list(marks):
        data = await s.scalar(select(Event.data).where(
            Event.room == room, Event.task_id == mark.id, Event.kind == "claimed",
            Event.agent.in_(CLOUD_AGENTS), Event.id > mark.body["event_id"]).order_by(Event.id).limit(1))
        found |= {mark.body.get("instance"), (data or {}).get("instance_id")} - {None}
    return found


async def spent(s: AsyncSession, room: str, launcher: str, now: datetime) -> bool:
    """The latest measurement of this subscription leaves less than the threshold. now: naive UTC."""
    idents = await _sessions(s, room, launcher, now - HORIZON)
    if not idents:
        return False
    latest = await s.scalar(select(Reg).where(
        Reg.executor_id.in_(idents), Reg.limits_measured_at > now - HORIZON,
    ).order_by(Reg.limits_measured_at.desc()).limit(1))
    return latest is not None and reserve.below(latest, now, (await reserve.current(s)).percent)
