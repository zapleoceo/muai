"""Оферы для office_wait: только живому ready и только по проектам, ещё стоящим в канарейке
(снятие флага прекращает выдачу сразу, room #8903)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch.canary import is_canary

MAX_OFFERS = 8


async def deliverable_offers(s: AsyncSession, executor_id: str,
                             now: datetime) -> list[dict[str, Any]]:
    rows = (await s.execute(select(OfficeOfferRow, RoomTaskRow.project, RoomTaskRow.title)
                            .join(RoomTaskRow, (RoomTaskRow.room == OfficeOfferRow.room)
                                  & (RoomTaskRow.task_id == OfficeOfferRow.task_id))
                            .where(OfficeOfferRow.executor_id == executor_id,
                                   OfficeOfferRow.state == "sent",
                                   OfficeOfferRow.expires_at > now)
                            .order_by(OfficeOfferRow.sent_at).limit(MAX_OFFERS))).all()
    return [{"offer_id": o.offer_id, "offer_epoch": o.offer_epoch, "task_id": o.task_id,
             "round": o.round, "expires_at": o.expires_at.isoformat(), "title": title,
             "project": project}
            for o, project, title in rows if is_canary(project)]
