"""Сверка неясной отправки: видел ли юзербот владельца это сообщение бота в личном чате."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from html import unescape

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

#: Часы Telegram и сервера расходятся, а время сообщения округлено до секунды.
CLOCK_SLACK = timedelta(seconds=5)
SCAN = 200


def visible_text(html: str) -> str:
    """Что видно в чате вместо HTML."""
    return unescape(re.sub(r"</?[a-z][^>]*>", "", html))


def _same(text: str) -> str:
    return " ".join(text.split())


async def bot_messages(since: datetime) -> list[tuple[str, int]]:
    """Сообщения бота владельцу после `since`: (текст, номер в событиях источника telegram)."""
    async with get_session() as s:
        rows = (await s.execute(
            select(EventRow.content_text, EventRow.metadata_)
            .where(EventRow.source == "telegram", EventRow.occurred_at >= since - CLOCK_SLACK)
            .order_by(EventRow.occurred_at.desc()).limit(SCAN))).all()
    found = []
    for content, meta in rows:
        info = meta or {}
        if (info.get("direction") != "received" or info.get("chat_kind") != "private"
                or not str(info.get("sender_username") or "").casefold().endswith("bot")):
            continue
        body = (content or "").partition("\n---\n")[2].removeprefix("[messagemediawebpage] ")
        message_id = info.get("msg_id")
        if type(message_id) is int and message_id > 0:
            found.append((body, message_id))
    return found


async def seen_in_chat(texts: tuple[str, ...], since: datetime) -> int | None:
    """→ номер сообщения, если бот уже показал такой текст после `since`."""
    wanted = {_same(text) for text in texts if text}
    return next((number for body, number in await bot_messages(since) if _same(body) in wanted), None)
