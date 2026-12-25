"""Telegram userbot — Telethon с StringSession из БД.

Слушает все incoming/outgoing сообщения из всех диалогов Димы.
Не зависит от файловой системы (нет sqlite3 baga в docker compose).
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import select
from telethon import TelegramClient, events, utils
from telethon.errors import BadRequestError, ForbiddenError, NotFoundError
from telethon.sessions import StringSession
from vera_shared.chat_activity import min_own_messages, own_message_count
from vera_shared.crypto import decrypt
from vera_shared.db.engine import get_session, init_engine
from vera_shared.db.models_sources import TelegramSessionRow
from vera_shared.ingest import insert_events
from vera_shared.ingest_policy import is_ignored_chat, is_ignored_sender
from vera_shared.media_policy import classify_chat_kind, media_skip_reason
from vera_shared.telegram_accounts import (
    TelegramSlot,
    telegram_account,
    telegram_active,
    telegram_pulse,
    telegram_slots,
)
from vera_shared.telegram_peer import marked_chat_id, reply_metadata
from vera_shared.timeutil import utc_naive_now

from ingestor_telegram.catchup import Catchup
from ingestor_telegram.entity_sync import sync_message_entities
from ingestor_telegram.message_parts import (
    body_text,
    media_of,
    sender_label,
    telegram_event_key,
)
from ingestor_telegram.message_spool import MessageSpool
from ingestor_telegram.react_private import private_proof
from ingestor_telegram.tools_http import build_app

log = logging.getLogger("tg")

API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
PHONE = os.environ["TELEGRAM_PHONE"]
# Том контейнера: несохранённые сообщения переживают выкладку.
SPOOL_DIR = Path(os.environ.get("TELEGRAM_SESSION_DIR", "/sessions")) / "unsaved"
# Telegram не отдаёт отправителя, повтор не поможет: неизвестно только имя. ValueError — Telethon
# не нашёл его или исчерпал свои повторы. FloodWait и отказ сессии сюда не входят, они пройдут.
SENDER_UNKNOWN = (ValueError, BadRequestError, ForbiddenError, NotFoundError)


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


class SessionChanged(Exception):
    """Аккаунт отключён или вошёл заново: сообщение сохранит следующее подключение."""


async def save_message(client: TelegramClient, msg, slot: TelegramSlot | None = None,
                       me_id: int | None = None) -> bool:
    """Сохранить одно сообщение как event source='telegram'. True — появилось новое событие.

    Временный сбой выходит исключением: вызывающий хранит сообщение и повторяет."""
    chat = await msg.get_chat()
    try:
        sender = await msg.get_sender()
    except SENDER_UNKNOWN as exc:
        log.warning("Telegram sender unknown (%s)", type(exc).__name__)
        sender = None

    # Telegram's service chat can contain account login codes.
    if getattr(sender, "id", None) == 777000 or getattr(chat, "id", None) == 777000:
        return False

    sender_name, sender_username = sender_label(sender)

    # Служебные боты в мозг не пишутся вообще (см. ingest_policy).
    if is_ignored_sender(sender_username):
        return False

    chat_title = (getattr(chat, "title", None) or
                  getattr(chat, "first_name", None) or "(private)")
    chat_type = type(chat).__name__.lower()

    # Чаты из денай-листа не пишем целиком — включая исходящие (в переписке
    # с ботом знакомств это 👎-свайпы, отправитель = сам Дима).
    if is_ignored_chat(getattr(chat, "username", None), chat_title):
        return False
    # Media — было: пустой text → событие терялось. Стало: всегда плейсхолдер
    # + media_kind в metadata. media_pending → отдельный воркер скачает и
    # распознает (vision/whisper), допишет content_text.
    media_kind, media_meta = media_of(msg)
    text = body_text((msg.message or msg.text or "")[:8000], media_kind, media_meta)
    if not text:
        # truly empty (no media, no caption) — skip to keep DB clean
        return False

    owner_id = me_id or (await client.get_me()).id
    own = sender.id == owner_id if sender else getattr(msg, "out", False)
    direction = "sent" if own else "received"
    author_role = "self" if direction == "sent" else "counterparty"
    author_label = (
        "Я"
        if author_role == "self"
        else (f"@{sender_username}" if sender_username else sender_name)
    )

    # Author: первая строка — однозначный маркер «своё/чужое». chat_title в
    # личке = собеседник; без явного author_role читатели путали его с автором.
    content = (
        f"Author: {author_label} [{author_role}]\n"
        f"From: {sender_name}\n"
        f"Chat: {chat_title} ({chat_type})\n"
        f"Date: {msg.date.isoformat() if msg.date else ''}\n"
        f"Direction: {direction}\n"
        f"---\n{text}"
    )

    chat_kind = classify_chat_kind(chat_type, getattr(chat, "megagroup", False))
    # Единая политика распознавания на все пути загрузки: голос/аудио всегда,
    # фото в личке всегда, в вещательном канале никогда, в группе — только где
    # владелец реально участвует. Событие всё равно сохраняется с плейсхолдером:
    # теряется только текст распознавания, а причина пропуска пишется в
    # метаданные, чтобы решение можно было пересмотреть.
    # Use exactly the peer id that Telethon returns as dialog.id in backfill.
    chat_id = marked_chat_id({"chat_id": chat.id, "chat_type": chat_type, "chat_kind": chat_kind})
    if chat_id is None:
        chat_id = utils.get_peer_id(chat)
    slot_id = slot.id if slot else "primary"
    account = telegram_account(slot_id)
    own_messages = (await own_message_count(chat_id) if slot_id == "primary"
                    else await own_message_count(chat_id, account=account))
    skip_reason = media_skip_reason(media_kind, chat_kind,
                                   own_messages=own_messages,
                                   min_own_messages=await min_own_messages())
    needs_recognition = skip_reason is None

    source_event_id = telegram_event_key(slot_id, chat_id, msg.id)
    proof = await private_proof(client, msg, chat, sender, owner_id) if slot_id == "primary" else {}
    if slot and not await telegram_active(slot):
        raise SessionChanged   # не успех: буфер удалил бы файл

    # Дедуп атомарный (ON CONFLICT) — общий с остальными источниками; повтор
    # того же сообщения (live + backfill) не вставляется и не синкает граф.
    inserted = await insert_events([{
        "source": "telegram",
        "source_event_id": source_event_id,
        "account": account,
        "category": chat_type,
        "content_text": content,
        "occurred_at": msg.date.replace(tzinfo=None) if msg.date else utc_naive_now(),
        "metadata_": {
            "chat_id": chat_id,
            "chat_type": chat_type,
            "chat_title": chat_title,
            "sender_id": sender.id if sender else None,
            "sender_username": sender_username,
            "direction": direction,
            "author_role": author_role,
            "author_label": author_label,
            "msg_id": msg.id,
            **reply_metadata(msg),
            **proof,
            "telegram_slot": slot_id,
            "telegram_label": slot.name if slot else "Основной",
            # chat_kind — единственное поле для различения приватный/группа/
            # канал, см. classify_chat_kind().
            "chat_kind": chat_kind,
            # Оставлены для обратной совместимости — НЕ используй is_channel
            # для «это вещательный канал», используй chat_kind=="channel".
            "is_channel": chat_type in {"channel"},
            "is_group": chat_type in {"chat", "chatfull"},
            "is_supergroup": chat_type == "channel" and getattr(chat, "megagroup", False),
            "media_kind": media_kind,
            "media_meta": media_meta or None,
            "needs_recognition": needs_recognition,
            # Причина пропуска и признак участия — чтобы граф связей и
            # доливка очереди решали по данным, а не по названию чата.
            "media_skip_reason": skip_reason,
            "owner_participates": own_messages > 0,
        },
        "triage_status": "media_pending" if needs_recognition else "pending",
    }])
    if not inserted:
        return False

    # Side-effect: keep entities/memberships in sync with reality.
    try:
        await sync_message_entities(chat, sender)
    except Exception as e:
        log.warning("entity_sync failed: %s", e)
    return True


class TelegramReceivers:
    """Separate live connections. Only the configured primary serves existing actions."""

    def __init__(self):
        self.clients = {}
        self.tasks = {}
        self.offline = build_app(None, media_client=self.media)
        self.app = self.offline

    async def media(self, slot_id):
        pair = self.clients.get(slot_id)
        if not pair or not await telegram_active(pair[0]):
            raise HTTPException(410, "Telegram account disconnected")
        return pair[1]

    async def route(self, scope, receive, send):
        if scope["path"] not in {"/healthz", "/media/download", "/media/info"}:
            pair = self.clients.get("primary")
            if not pair or not await telegram_active(pair[0]):
                return await JSONResponse({"error": "primary offline"}, status_code=503)(scope, receive, send)
        return await self.app(scope, receive, send)

    async def _heartbeat(self, slot):
        while True:
            try:
                await telegram_pulse(slot, True)
            except Exception as exc:
                log.warning("Telegram heartbeat failed (%s)", type(exc).__name__)
            await asyncio.sleep(30)

    async def listen(self, slot):
        from ingestor_telegram.avatar_backfill import run_avatar_backfill

        client = TelegramClient(StringSession(decrypt(slot.encrypted)), API_ID, API_HASH)
        background = []
        me_id: int | None = None

        async def save(message) -> bool:
            return await save_message(client, message, slot, me_id)

        spool = MessageSpool(SPOOL_DIR / slot.id, client, save)
        catchup = Catchup(client, slot, spool.store, hold=lambda: spool.only_in_memory)

        @client.on(events.NewMessage(incoming=True, outgoing=True))
        async def on_new(event):
            await spool.store(event.message)

        await catchup.prepare()
        try:
            async with asyncio.timeout(45):
                await client.connect()
                if not await client.is_user_authorized() or not await telegram_active(slot):
                    return
                me_id = (await client.get_me()).id
            self.clients[slot.id] = (slot, client)
            if slot.id == "primary":
                self.app = build_app(client, media_client=self.media)
                background.append(asyncio.create_task(run_avatar_backfill(client)))
            background += [asyncio.create_task(job) for job in (
                self._heartbeat(slot), spool.run(), catchup.run())]
            log.info("Telegram listener connected (primary=%s)", slot.id == "primary")
            await client.run_until_disconnected()
        finally:
            self.clients.pop(slot.id, None)
            if slot.id == "primary":
                self.app = self.offline
            for job in background:
                job.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            await client.disconnect()

    async def _worker(self, slot):
        while True:
            try:
                await self.listen(slot)
            except Exception as exc:
                log.warning("Telegram listener unavailable (%s)", type(exc).__name__)
            try:
                await telegram_pulse(slot, False)
            except Exception as exc:
                log.warning("Telegram status unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(60)

    async def reconcile(self, slots):
        active = {s.id: s for s in slots if s.active}
        for key, (revision, task) in list(self.tasks.items()):
            if key not in active or active[key].revision != revision or task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.tasks.pop(key)
        for key, slot in active.items():
            if key not in self.tasks:
                self.tasks[key] = (slot.revision, asyncio.create_task(self._worker(slot)))

    async def watch(self):
        try:
            while True:
                try:
                    await self.reconcile(await telegram_slots())
                except Exception as exc:
                    log.warning("Telegram refresh failed (%s)", type(exc).__name__)
                await asyncio.sleep(5)
        finally:
            await self.reconcile([])


async def main():
    import uvicorn

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await init_engine()
    pool = TelegramReceivers()
    config = uvicorn.Config(pool.route, host="0.0.0.0", port=8000, interface="asgi3", lifespan="off",
                            log_level="warning", access_log=False)
    watcher = asyncio.create_task(pool.watch())
    try:
        await uvicorn.Server(config).serve()
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
