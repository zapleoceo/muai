"""Сверка неясной отправки: видел ли юзербот владельца это сообщение бота в личном чате."""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from html import unescape

from sqlalchemy import ColumnElement, String, cast, func, or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

#: Часы Telegram и сервера расходятся, а время сообщения округлено до секунды.
CLOCK_SLACK = timedelta(seconds=5)
SCAN = 200
VERA_BOT = "Dimondra_Ai_Bot"


def visible_text(html: str) -> str:
    """Что видно в чате вместо HTML."""
    return unescape(re.sub(r"</?[a-z][^>]*>", "", html))


def _from_vera() -> ColumnElement[bool]:
    """Только бот Веры: по номеру из его токена либо по имени. Другие боты пишут похожее."""
    name = (os.getenv("TELEGRAM_BOT_USERNAME") or VERA_BOT).removeprefix("@").lower()
    sender = func.lower(EventRow.metadata_["sender_username"].as_string()) == name
    number = os.getenv("TELEGRAM_BOT_TOKEN", "").partition(":")[0]
    if not number.isdecimal():
        return sender
    return or_(sender, cast(EventRow.metadata_["sender_id"].as_string(), String) == number)


async def bot_messages(since: datetime) -> list[tuple[str, int]]:
    """Сообщения бота Веры владельцу после `since`: (текст, номер в событиях источника telegram)."""
    async with get_session() as s:
        rows = (await s.execute(
            select(EventRow.content_text, EventRow.metadata_)
            .where(EventRow.source == "telegram", EventRow.occurred_at >= since - CLOCK_SLACK,
                   EventRow.metadata_["direction"].as_string() == "received",
                   EventRow.metadata_["chat_kind"].as_string() == "private", _from_vera())
            .order_by(EventRow.occurred_at.desc()).limit(SCAN))).all()
    found = []
    for content, meta in rows:
        info = meta or {}
        body = (content or "").partition("\n---\n")[2].removeprefix("[messagemediawebpage] ")
        message_id = info.get("msg_id")
        if type(message_id) is int and message_id > 0:
            found.append((body, message_id))
    return found


async def _same(since: datetime, texts: tuple[str, ...]) -> list[int]:
    same = {" ".join(text.split()) for text in texts}
    return [number for body, number in await bot_messages(since) if " ".join(body.split()) in same]


async def shown_since(since: datetime, *texts: str) -> int | None:
    """Номер сообщения бота после `since` с одним из этих текстов."""
    return next(iter(await _same(since, texts)), None)


async def times_shown(since: datetime, *texts: str) -> int:
    """Сколько таких сообщений бота после `since`."""
    return len(await _same(since, texts))
