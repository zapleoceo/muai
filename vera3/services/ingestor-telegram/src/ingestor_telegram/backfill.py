"""Backfill TG history — пройдись по всем диалогам и подтяни старые сообщения.

Запуск: docker exec vera3-ingestor-telegram python -m ingestor_telegram.backfill

Политика распознавания медиа — общая с живым юзерботом
(`vera_shared.media_policy`). До 2026-08-27 здесь была своя захардкоженная:
любое фото → распознавать, а статичные webp-стикеры → в vision, хотя политика
говорит «стикеры никогда». Плюс не писался `chat_kind`, из-за чего 679 старых
записей в очереди на распознавание не знали, из канала они или из лички.
Отсюда и брались фото вещательных каналов в дефицитном vision-пуле.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

from telethon import TelegramClient
from vera_shared.chat_activity import min_own_messages, own_message_count
from vera_shared.db.engine import init_engine
from vera_shared.ingest import insert_events
from vera_shared.media_policy import classify_chat_kind, media_skip_reason
from vera_shared.telegram_peer import reply_metadata
from vera_shared.timeutil import utc_naive_now

from ingestor_telegram.message_parts import (
    body_text,
    media_of,
    sender_label,
    telegram_event_key,
)

log = logging.getLogger("tg-backfill")

API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
SESSION_DIR = Path(os.environ.get("TELEGRAM_SESSION_DIR", "/sessions"))
SESSION_NAME = "userbot"

# Сколько дней истории качать
DAYS_BACK = int(os.environ.get("BACKFILL_DAYS_BACK", "30"))
# Сколько сообщений на диалог максимум
MAX_PER_DIALOG = int(os.environ.get("BACKFILL_MAX_PER_DIALOG", "500"))


async def backfill_dialog(client: TelegramClient, dialog, cutoff: datetime, me,
                          min_own: int) -> int:
    """Backfill сообщений из одного диалога с момента cutoff."""
    specs: list[dict] = []
    try:
        async for msg in client.iter_messages(dialog.id, limit=MAX_PER_DIALOG):
            if not msg.date:
                continue
            if msg.date.replace(tzinfo=None) < cutoff:
                break

            media_kind, media_meta = media_of(msg)
            text = body_text((msg.message or "")[:8000], media_kind, media_meta)
            if not text:
                continue

            sender = None
            with contextlib.suppress(Exception):
                sender = await msg.get_sender()

            sender_name, sender_username = sender_label(sender)
            chat_title = getattr(dialog, "title", "(private)") or "(private)"
            direction = "sent" if (sender and sender.id == me.id) else "received"
            author_role = "self" if direction == "sent" else "counterparty"
            author_label = (
                "Я"
                if author_role == "self"
                else (f"@{sender_username}" if sender_username else sender_name)
            )

            content = (
                f"Author: {author_label} [{author_role}]\n"
                f"From: {sender_name}\n"
                f"Chat: {chat_title}\n"
                f"Date: {msg.date.isoformat()}\n"
                f"Direction: {direction}\n"
                f"---\n{text}"
            )

            # chat_type выводим так же, как живой юзербот: по классу сущности
            # Telethon. Супергруппа приходит как Channel, поэтому megagroup —
            # обязательный второй аргумент.
            entity = dialog.entity
            chat_kind = classify_chat_kind(type(entity).__name__.lower(),
                                           bool(getattr(entity, "megagroup", False)))
            own_messages = await own_message_count(dialog.id)
            skip_reason = media_skip_reason(media_kind, chat_kind,
                                           own_messages=own_messages,
                                           min_own_messages=min_own)
            needs_recognition = skip_reason is None

            sid = telegram_event_key("primary", dialog.id, msg.id)

            specs.append({
                "source": "telegram",
                "source_event_id": sid,
                "account": "userbot",
                "category": "message",
                "content_text": content,
                "occurred_at": msg.date.replace(tzinfo=None),
                "metadata_": {
                    "chat_id": dialog.id,
                    "chat_type": type(entity).__name__.lower(),
                    "chat_title": chat_title,
                    "chat_kind": chat_kind,
                    "sender_id": sender.id if sender else None,
                    "sender_username": sender_username,
                    "direction": direction,
                    "author_role": author_role,
                    "author_label": author_label,
                    "msg_id": msg.id,
                    **reply_metadata(msg),
                    "media_kind": media_kind,
                    "media_meta": media_meta or None,
                    "needs_recognition": needs_recognition,
                    "media_skip_reason": skip_reason,
                    "owner_participates": own_messages > 0,
                },
                "triage_status": "media_pending" if needs_recognition else "pending",
            })
    except Exception as e:
        log.warning("Dialog %s failed: %s", dialog.id, e)
    # Пишем и то, что успели собрать до сбоя диалога: раньше каждое сообщение
    # коммитилось сразу, и частичный диалог не терялся. Дедуп — атомарный
    # ON CONFLICT в insert_events, как у живого юзербота и шлюза.
    try:
        return len(await insert_events(specs))
    except Exception as e:
        log.warning("Dialog %s failed: %s", dialog.id, e)
        return 0


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await init_engine()

    client = TelegramClient(str(SESSION_DIR / SESSION_NAME), API_ID, API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        log.error("NOT AUTHORIZED — нужен re-auth с SMS")
        return

    me = await client.get_me()
    # Порог участия читаем один раз на прогон: он настройка, а не константа,
    # но меняться посреди бэкфилла ему незачем.
    min_own = await min_own_messages()
    cutoff = utc_naive_now() - timedelta(days=DAYS_BACK)
    log.info("Backfilling TG dialogs since %s for @%s", cutoff.date(), me.username)

    total_inserted = 0
    n_dialogs = 0
    async for dialog in client.iter_dialogs():
        n_dialogs += 1
        title = getattr(dialog, "title", None) or getattr(dialog.entity, "first_name", "?")
        n = await backfill_dialog(client, dialog, cutoff, me, min_own)
        total_inserted += n
        log.info("[%s/?] dialog '%s' (id=%s): +%s new (running total: %s)",
                 n_dialogs, title[:30], dialog.id, n, total_inserted)
        # rate-limit friendly
        await asyncio.sleep(1)

    log.info("DONE: %s dialogs, %s new events", n_dialogs, total_inserted)
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
