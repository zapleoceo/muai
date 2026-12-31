"""Operations on dialogs of the connected Telegram account."""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

from telethon import TelegramClient, types
from telethon.tl.functions.messages import GetScheduledHistoryRequest
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_media, duet_pending
from vera_shared.db.duet_grants import DuetGrant
from vera_shared.db.duet_usage import Denied
from vera_shared.office.policy.action import GuardAction, GuardFacts
from vera_shared.office.policy.service import check_action
from vera_shared.telegram_text import hidden_links

from ingestor_telegram.duet_pages import DialogPages

log = logging.getLogger(__name__)


async def check_account(client: TelegramClient) -> int:
    expected = os.getenv("OWNER_TELEGRAM_ID", "")
    if not expected.isdecimal() or int(expected) <= 0:
        raise Denied(503, "owner_account_unconfigured")
    me = await client.get_me()
    if me is None or me.id != int(expected):
        raise Denied(403, "wrong_telegram_account")
    return me.id


async def dialogs(pages: DialogPages, owner: int, grant: DuetGrant, limit: int, after: int | None,
                  query: str | None, cursor: str | None) -> dict[str, Any]:
    items, meta = await pages.page(owner, grant, "chats", query, None, limit, cursor, after)
    rows = [{"chat_id": d.id, "title": d.name} for d in items]
    legacy = rows[-1]["chat_id"] if rows and meta["next_cursor"] else None
    if query is None and cursor is None and not meta["partial"]:
        return {"dialogs": rows, "next_chat_id": None}
    return {"dialogs": rows, "next_chat_id": legacy, **meta}


async def _dialog(client: TelegramClient, chat_id: int) -> Any:
    # Resolvable usernames and public channels are not necessarily the owner's dialogs.
    async for dialog in client.iter_dialogs():
        if dialog.id == chat_id:
            return dialog
    raise Denied(404, "dialog_not_found")


async def find_dialog(client: TelegramClient, chat_id: int) -> Any:
    """One of the owner's own dialogs, or Denied 404."""
    return await _dialog(client, chat_id)


def _message(message: Any) -> dict[str, Any]:
    return {"id": message.id, "chat_id": message.chat_id, "sender_id": message.sender_id,
            "from_self": bool(message.out), "text": message.raw_text or "",
            "has_media": bool(message.media), "date": message.date.isoformat()}


async def scheduled(client: TelegramClient, chat_id: int) -> dict[str, Any]:
    dialog = await _dialog(client, chat_id)
    rows = []
    history = await client(GetScheduledHistoryRequest(dialog.input_entity, hash=0))
    for message in history.messages:
        reply = message.reply_to
        rows.append({
            "id": message.id, "text": message.message, "scheduled_utc": message.date.isoformat(),
            "reply_to": getattr(reply, "reply_to_msg_id", None),
            "topic_id": (reply.reply_to_top_id or reply.reply_to_msg_id)
            if getattr(reply, "forum_topic", False) else None,
        })
    return {"chat_id": chat_id, "source": "telegram_scheduled_history", "messages": rows}


async def history(client: TelegramClient, chat_id: int, limit: int, before: int) -> dict[str, Any]:
    dialog = await _dialog(client, chat_id)
    rows = [_message(m) async for m in client.iter_messages(
        dialog.input_entity, limit=limit + 1, offset_id=before)]
    return {"messages": rows[:limit],
            "next_before_id": rows[limit - 1]["id"] if len(rows) > limit else None}


async def search(pages: DialogPages, owner: int, grant: DuetGrant, query: str, chat_id: int | None,
                 limit: int, cursor: str | None) -> dict[str, Any]:
    items, meta = await pages.page(owner, grant, "search", query, chat_id, limit, cursor)
    return {"messages": [_message(m) for m in items], **meta}


async def _reply_to_bot(client: TelegramClient, dialog: Any, reply_to: int) -> bool:
    """True when the replied message is a bot's, or when its sender cannot be determined."""
    try:
        message = await client.get_messages(dialog.input_entity, ids=reply_to)
        sender = await message.get_sender()
    except Exception as exc:
        log.info("telegram_duet: sender of the replied message unknown: %s", type(exc).__name__)
        return True
    return sender is None or bool(getattr(sender, "bot", False))


async def preview(client: TelegramClient, chat_id: int, reply_to: int | None = None) -> dict[str, Any]:
    dialog = await _dialog(client, chat_id)
    entity = getattr(dialog, "entity", None)
    to_bot = entity is None or bool(getattr(entity, "bot", False))
    if reply_to is not None and not to_bot:
        to_bot = await _reply_to_bot(client, dialog, reply_to)
    return {"chat_id": chat_id, "chat_title": dialog.name, "to_bot": to_bot}


async def send_approved(client: TelegramClient, chat_id: int, text: str, reply_to: int | None,
                        last_check: Callable[[], Awaitable[None]]) -> int:
    """Send what the owner approved with the bot button; returns the new message id."""
    message_id, _ = await send_checked(client, chat_id, text, reply_to, last_check)
    return message_id


def linked(text: str) -> tuple[str, dict[str, list[types.MessageEntityTextUrl]]]:
    plain, links = hidden_links(text)
    return plain, {"formatting_entities": [types.MessageEntityTextUrl(*link) for link in links]} if links else {}


async def send_checked(client: TelegramClient, chat_id: int, text: str, reply_to: int | None,
                       last_check: Callable[[], Awaitable[None]]) -> tuple[int, str]:
    """Existing dialog, Office policy, then last_check right before Telegram: (id, chat title)."""
    dialog = await _send_target(client, chat_id)
    plain, options = linked(text)
    await last_check()
    message = await client.send_message(dialog.input_entity, plain, reply_to=reply_to,
                                        parse_mode=None, link_preview=False, **options)
    return int(message.id), str(dialog.name or "")


async def _send_target(client: TelegramClient, chat_id: int) -> Any:
    dialog = await _dialog(client, chat_id)
    decision = await check_action(GuardAction(
        kind="send_message", actor=duet.ACTOR, facts=GuardFacts(live_send=True, trust_class="agent")))
    if not decision.allowed:
        raise Denied(403, "send_blocked_by_policy")
    return dialog


async def send_attachment(client: TelegramClient, item: duet_pending.Pending,
                          last_check: Callable[[], Awaitable[None]]) -> int:
    try:
        async with duet_media.materialize(item) as (path, meta):
            await _send_target(client, item.chat_id)
            await last_check()
            uploaded = await client.upload_file(str(path), file_name=meta["filename"], file_size=meta["bytes"])
    except TimeoutError:
        raise Denied(504, "telegram_unavailable") from None
    if meta["mode"] == "photo":
        media = types.InputMediaUploadedPhoto(file=uploaded)
    else:
        media = types.InputMediaUploadedDocument(
            file=uploaded, mime_type="application/octet-stream",
            attributes=[types.DocumentAttributeFilename(meta["filename"])], force_file=True)
    # Upload is not delivery. A revoke during it must stop the final send.
    async with asyncio.timeout(25):
        await check_account(client)
        dialog = await _send_target(client, item.chat_id)
        await last_check()
        caption, options = linked(item.text or "")
        sent = await client.send_file(dialog.input_entity, media, caption=caption,
                                      parse_mode=None, reply_to=item.reply_to, **options)
        return int(sent.id)
