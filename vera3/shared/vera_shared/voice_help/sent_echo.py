"""Что и когда ушло владельцу по команде: отпечаток для сверки с чатом при неясном исходе.

Пишется до отправки ключом `KEY` в `voice_command_queue.source`, без миграции и без самого
текста. Номеров для сверки нет: бот и юзербот видят одно сообщение под разными номерами.
Поэтому одинаковый текст другой просьбы отличается счётом: сообщений в чате должно быть
больше, чем таких же отправок по другим командам.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.voice_help.chat_echo import bot_messages, visible_text
from vera_shared.voice_help.delivery_claim import _swap
from vera_shared.voice_help.send_policy import stamp

KEY = "sent_echo"
KEEP = 6
#: Чужая отправка могла начаться раньше нашей, а появиться в чате уже после неё.
MARGIN = timedelta(minutes=5)


def _digest(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()[:24]


async def remember_sent(command_id: str, html: str, text: str, now: datetime) -> None:
    """Перед отправкой. `html` и `text` — два вида одного сообщения."""
    entry = {"at": now.isoformat(), "same": sorted({_digest(visible_text(html)), _digest(text)})}

    def put(current: dict[str, Any] | None) -> dict[str, Any]:
        return {"last": entry["at"], "sent": [*(current or {}).get("sent", []), entry][-KEEP:]}

    await _swap(command_id, put, KEY)


async def seen_sent(command_id: str, claimed_at: str | None) -> int | None:
    """→ номер сообщения, если отправка по заявке от `claimed_at` видна в чате.

    Отпечаток старше заявки — от прошлого сообщения: эта отправка упала, не начавшись."""
    async with get_session() as s:
        row = await s.get(VoiceCommandRow, command_id)
        mine = (((row.source if row else None) or {}).get(KEY) or {}).get("sent")
    claimed = stamp(claimed_at)
    if not mine or claimed is None or (since := stamp(mine[-1]["at"])) is None or since < claimed:
        return None
    same = set(mine[-1]["same"])
    found = [number for body, number in await bot_messages(since) if _digest(body) in same]
    if not found:
        return None
    edge = (since - MARGIN).isoformat()
    async with get_session() as s:
        rows = (await s.scalars(select(VoiceCommandRow.source).where(
            VoiceCommandRow.command_id != command_id,
            VoiceCommandRow.source[(KEY, "last")].as_string() >= edge))).all()
    others = sum(entry["at"] >= edge and bool(same & set(entry["same"]))
                 for source in rows for entry in source[KEY]["sent"])
    return found[0] if len(found) > others else None
