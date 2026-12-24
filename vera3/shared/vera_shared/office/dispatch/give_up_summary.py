"""Одна сводка в день о карточках, для которых автоподбор исполнителя брокера остановлен.

Сообщения комнаты не меняются, поэтому сводка уходит, когда день (UTC) кончился: первым проходом
следующего. Дни, которые процесс простоял, досылаются. Причина каждой карточки — в её заметке."""
from __future__ import annotations

import os
from datetime import datetime, time, timedelta

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch.shadow import DISPATCHER_AGENT
from vera_shared.office.dispatch.waits_repo import given_up
from vera_shared.office.executors.broker_alerts import alert_gave_up
from vera_shared.office.executors.broker_config import ENV

SUMMARY_DAYS = 3


async def summarise_give_ups(room: str, now: datetime) -> None:
    if not os.environ.get(ENV, "").strip():
        return  # исполнители брокера выключены, в реестре остались только старые записи
    today = datetime.combine(now.date(), time())
    async with get_session() as s:
        days = await given_up(s, room, today - timedelta(days=SUMMARY_DAYS), today)
    for day, task_ids in days.items():
        await alert_gave_up(DISPATCHER_AGENT, room, day, task_ids)
