"""Настройки подключения Telegram и загрузка основной сессии из БД."""
from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import select
from vera_shared.crypto import decrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models_sources import TelegramSessionRow

API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
PHONE = os.environ["TELEGRAM_PHONE"]
# Том контейнера: несохранённые сообщения переживают выкладку.
SPOOL_DIR = Path(os.environ.get("TELEGRAM_SESSION_DIR", "/sessions")) / "unsaved"


async def load_session_string() -> str:
    async with get_session() as s:
        row = (await s.execute(
            select(TelegramSessionRow)
            .where(TelegramSessionRow.phone == PHONE)
            .where(TelegramSessionRow.is_active.is_(True))
        )).scalar_one_or_none()
    if row is None:
        raise RuntimeError("No active primary session. "
                           "Run scripts/extract_tg_session.py first.")
    return decrypt(row.session_string_enc)
