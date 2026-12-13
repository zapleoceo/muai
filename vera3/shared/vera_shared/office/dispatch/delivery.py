"""Оферы для office_wait: только живому ready и только по проектам, ещё стоящим в канарейке
(снятие флага прекращает выдачу при следующем вызове). Заголовок и проект задачи
раскрываются, только если текущая версия допуска проекта называет принципала исполнителя;
иначе офер непрозрачен — лишь его id, эпоха и срок (Dot room #8918)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch.canary import is_canary
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.project_key import project_key_or_none

MAX_OFFERS = 8


async def _granted(s: AsyncSession, room: str, project: str | None, principal: str) -> bool:
    key = project_key_or_none(project)
    if key is None:
        return False
    return principal in policy_repo.principals_of(await policy_repo.current_grant(s, room, key))


async def deliverable_offers(s: AsyncSession, executor_id: str, principal: str,
                             now: datetime) -> list[dict[str, Any]]:
    rows = (await s.execute(select(OfficeOfferRow, RoomTaskRow.project, RoomTaskRow.title)
                            .join(RoomTaskRow, (RoomTaskRow.room == OfficeOfferRow.room)
                                  & (RoomTaskRow.task_id == OfficeOfferRow.task_id))
                            .where(OfficeOfferRow.executor_id == executor_id,
                                   OfficeOfferRow.state == "sent",
                                   OfficeOfferRow.expires_at > now)
                            .order_by(OfficeOfferRow.sent_at).limit(MAX_OFFERS))).all()
    out: list[dict[str, Any]] = []
    for o, project, title in rows:
        if not is_canary(project):
            continue
        offer: dict[str, Any] = {"offer_id": o.offer_id, "offer_epoch": o.offer_epoch,
                                 "expires_at": o.expires_at.isoformat()}
        if await _granted(s, o.room, project, principal):
            offer |= {"task_id": o.task_id, "round": o.round, "title": title,
                      "project": project}
        out.append(offer)
    return out
