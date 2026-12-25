"""SQL сводки коннекторов: признаки строк без имён, ключей и текстов ошибок.

Функции принимают уже открытый сеанс: `connector_list` читает все таблицы одним сеансом
по очереди, а не держит по соединению на источник.
"""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import false, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models import EventRow
from vera_shared.db.models_sources import (
    GmailAccountRow,
    InstagramSessionRow,
    SlackAuthRow,
    TelegramSessionRow,
    TrelloBoardRow,
)
from vera_shared.events.visibility import HIDDEN_STATUS

MODELS = {
    "telegram": TelegramSessionRow, "gmail": GmailAccountRow, "slack": SlackAuthRow,
    "instagram": InstagramSessionRow, "trello": TrelloBoardRow,
}


async def catalog_summary(db: AsyncSession, key: str) -> dict:
    """Состояние источника каталога по признакам его строк."""
    model = MODELS[key]
    # Не читаем сами аккаунты, last_error может содержать персональные данные.
    expired = model.needs_reauth if key == "gmail" else false()
    failed = model.last_error.is_not(None) if key in {"gmail", "slack", "trello"} else false()
    last = model.last_ok_at if key in {"slack", "gmail"} else model.last_polled_at
    rows = (await db.execute(select(model.is_active, expired, failed, last))).all()
    seen = max((stamp for *_, stamp in rows if stamp), default=None)
    active = sum(1 for enabled, _, _, _ in rows if enabled)
    usable = sum(1 for enabled, stale, _, _ in rows if enabled and not stale)
    if any(enabled and stale for enabled, stale, _, _ in rows):
        status = "partial" if usable else "expired"
    elif any(error and (enabled or (key == "slack" and not active)) for enabled, _, error, _ in rows):
        status = "error" if usable else "expired"
    elif key == "trello":
        status = "boards" if usable else "manual"
    elif usable:
        status = "connected"
    else:
        status = "inactive" if rows else "new"
    return {"state": status, "active": active, "usable": usable,
            "last_seen": seen.replace(tzinfo=UTC).isoformat() if seen else None}


async def legacy_listener_stamp(db: AsyncSession) -> datetime | None:
    """Время последней доставки старого Listener. Очередь не доказывает, что процесс на связи."""
    return await db.scalar(select(func.max(EventRow.received_at)).where(
        EventRow.source == "voice", EventRow.category == "conversation",
        EventRow.account == "laptop", EventRow.triage_status != HIDDEN_STATUS))
