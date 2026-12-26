"""Картинки личных чатов WhatsApp в очереди распознавания: включатель и предел расхода на старые.

Решение владельца 26.12.2026: отправлять, как из Telegram, новые и старые; за старые не больше 3 $.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import text

from vera_shared.control import get_control
from vera_shared.db.engine import get_session

#: Время включения (ISO, UTC). Пусто — картинки WhatsApp в очередь не ставятся.
#: Что пришло раньше этого времени, то старое.
SINCE_KEY = "media_whatsapp_since"
OLD_BUDGET_USD = 3.0
#: Худшая цена одной картинки: три попытки по 0,0073 $.
WORST_USD = 0.022

_SPENT = text("""
    SELECT COALESCE(SUM(u.cost_usd), 0) FROM usage_log u JOIN events e ON e.id = u.event_id
    WHERE u.workflow = 'media_vision' AND e.source = 'whatsapp'
      AND e.metadata->>'media_kind' = 'image' AND e.occurred_at < :since""")
_QUEUED = text("""
    SELECT COUNT(*) FROM events
    WHERE triage_status = 'media_pending' AND source = 'whatsapp'
      AND metadata->>'media_kind' = 'image' AND occurred_at < :since""")


async def since() -> datetime | None:
    value = await get_control(SINCE_KEY)
    return datetime.fromisoformat(value) if value else None


async def old_allowance(at: datetime) -> int:
    """Сколько старых картинок можно добавить в очередь: стоящие в ней считаются по худшей цене."""
    async with get_session() as s:
        spent = (await s.execute(_SPENT, {"since": at})).scalar_one()
        queued = (await s.execute(_QUEUED, {"since": at})).scalar_one()
    return max(0, int((OLD_BUDGET_USD - spent) / WORST_USD) - queued)
