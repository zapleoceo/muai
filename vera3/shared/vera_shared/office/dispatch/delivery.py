"""Оферы для office_wait: только живому ready и только по проектам, ещё стоящим в канарейке
(снятие флага прекращает выдачу при следующем вызове). Офер всегда непрозрачен — id,
эпоха и срок: название и проект задачи исполнитель узнаёт только из подтверждённого
office_accept (Dot room #8918, #8939). У предложения пачки к ним добавлены число карточек и их
приоритеты (`batch_offer`), тоже без названий."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch import offer_batches
from vera_shared.office.dispatch.canary import accepts_offers

MAX_OFFERS = 8


async def deliverable_offers(s: AsyncSession, executor_id: str,
                             now: datetime, *, room: str | None = None) -> list[dict[str, Any]]:
    rows = (await s.execute(select(OfficeOfferRow, RoomTaskRow.project)
                            .join(RoomTaskRow, (RoomTaskRow.room == OfficeOfferRow.room)
                                  & (RoomTaskRow.task_id == OfficeOfferRow.task_id))
                            .where(OfficeOfferRow.executor_id == executor_id,
                                   OfficeOfferRow.state == "sent",
                                   OfficeOfferRow.room == room if room is not None else True,
                                   OfficeOfferRow.expires_at > now)
                            .order_by(OfficeOfferRow.sent_at).limit(MAX_OFFERS))).all()
    offers = [o for o, project in rows if accepts_offers(project)]
    batches = await offer_batches.shown(s, executor_id, offers)
    return [{"offer_id": o.offer_id, "offer_epoch": o.offer_epoch, "expires_at": o.expires_at.isoformat(),
             **({offer_batches.KEY: batches[o.offer_id]} if o.offer_id in batches else {})}
            for o in offers]
