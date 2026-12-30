"""Разбор одного сообщения Telegram, определение автора и запись события."""
from __future__ import annotations

import logging

from telethon import TelegramClient, utils
from telethon.errors import BadRequestError, ForbiddenError, NotFoundError
from vera_shared.chat_activity import min_own_messages, own_message_count
from vera_shared.db.engine import get_session
from vera_shared.ingest import insert_events
from vera_shared.ingest_policy import is_ignored_chat, is_ignored_sender
from vera_shared.media_policy import classify_chat_kind, media_skip_reason
from vera_shared.projects.rules import BEER_AI
from vera_shared.projects.telegram_binding import bound_groups, primary_group
from vera_shared.telegram_accounts import (
    TelegramSlot,
    telegram_account,
    telegram_active,
)
from vera_shared.telegram_peer import marked_chat_id, reply_metadata
from vera_shared.timeutil import utc_naive_now

from ingestor_telegram.entity_sync import sync_message_entities
from ingestor_telegram.message_parts import (
    body_text,
    media_of,
    sender_label,
    telegram_event_key,
)
from ingestor_telegram.react_private import private_proof

log = logging.getLogger("tg")


class SessionChanged(Exception):
    """Аккаунт отключён или вошёл заново: сообщение сохранит следующее подключение."""


async def save_message(client: TelegramClient, msg, slot: TelegramSlot | None = None,
                       me_id: int | None = None) -> bool:
    """Сохранить одно сообщение как event source='telegram'. True — появилось новое событие.

    Временный сбой выходит исключением: вызывающий хранит сообщение и повторяет."""
    chat = await msg.get_chat()
    try:
        sender = await msg.get_sender()
    except (ValueError, BadRequestError, ForbiddenError, NotFoundError):   # отправителя не отдают, повтор не поможет
        sender = None

    # Telegram's service chat can contain account login codes.
    if 777000 in (getattr(sender, "id", None), getattr(msg, "sender_id", None)) or getattr(chat, "id", None) == 777000:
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
    project = None
    if key := primary_group(account, {"chat_id": chat_id, "chat_kind": chat_kind}):
        async with get_session() as db:
            if key in await bound_groups(db, [key]):
                project = BEER_AI
    if slot and not await telegram_active(slot):
        raise SessionChanged   # не успех: буфер удалил бы файл

    # Дедуп атомарный (ON CONFLICT) — общий с остальными источниками; повтор
    # того же сообщения (live + backfill) не вставляется и не синкает граф.
    inserted = await insert_events([{
        "source": "telegram",
        "source_event_id": source_event_id,
        "account": account,
        "project": project,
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
        log.warning("entity_sync failed: %s", type(e).__name__)
    return True
