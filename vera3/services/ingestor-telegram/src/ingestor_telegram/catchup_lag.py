"""Chats the catch-up could not read although Telegram answers for the others.

Such a chat gets its own mark, kept in the database, and stops holding the account's mark.
It is tried again after half an hour, then rarer, down to once a day, always from the same
place, and is never given up.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from vera_shared.timeutil import utc_naive_now

from ingestor_telegram.catchup_store import load_lagging, save_lagging

log = logging.getLogger("tg")

PAUSE_MIN = timedelta(minutes=30)
PAUSE_MAX = timedelta(days=1)


class LaggingChats:
    def __init__(self, slot_id: str) -> None:
        self._slot_id = slot_id
        self._chats: dict[str, dict] = {}

    async def load(self) -> None:
        self._chats = await load_lagging(self._slot_id)

    def __contains__(self, chat_id: int) -> bool:
        return str(chat_id) in self._chats

    def due(self) -> dict[int, datetime]:
        """Chats to try now, each with the moment to read from."""
        now = utc_naive_now()
        return {int(chat): datetime.fromisoformat(row["since"]) for chat, row in self._chats.items()
                if datetime.fromisoformat(row["next"]) <= now}

    async def add(self, chat_id: int, since: datetime, reason: str) -> None:
        """Raises when the record cannot be stored: then the account's mark must not move either."""
        old = self._chats.get(str(chat_id), {"since": since.isoformat(), "tries": 0})
        pause = min(PAUSE_MAX, PAUSE_MIN * 2 ** min(old["tries"], 10))
        row = {"since": old["since"], "tries": old["tries"] + 1, "next": (utc_naive_now() + pause).isoformat()}
        await self._store({**self._chats, str(chat_id): row})
        log.error("Telegram chat %s lags behind since %s, try %d (%s)", chat_id, row["since"], row["tries"], reason)

    async def drop(self, chat_id: int) -> None:
        if chat_id in self:
            await self._store({k: v for k, v in self._chats.items() if k != str(chat_id)})

    async def _store(self, chats: dict[str, dict]) -> None:
        await save_lagging(self._slot_id, chats)
        self._chats = chats
