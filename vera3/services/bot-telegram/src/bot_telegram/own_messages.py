"""Deliver what an agent wrote to the owner himself with text links and no buttons.

The text stays encrypted in telegram_duet_pending, so it does not pass through the common mail."""
from __future__ import annotations

import logging
from datetime import datetime

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramServerError,
)
from aiogram.types import FSInputFile, LinkPreviewOptions, MessageEntity
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_media
from vera_shared.db import duet_own as own
from vera_shared.db import duet_pending as pending
from vera_shared.db.duet_usage import Denied
from vera_shared.hub.telegram import family_agent
from vera_shared.office import outbound, outbound_journal, outbound_message
from vera_shared.telegram_text import MAX_UNITS, hidden_links, utf16_len
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.chat_echo import shown_since
from vera_shared.voice_help.send_policy import REPEAT_NOTE

log = logging.getLogger(__name__)


async def _journal(item: pending.Pending, status: str) -> None:
    """The outcome in the card, if there is one. A failed write never turns into a second send."""
    try:
        card = await outbound_journal.find(item.id)
        if card is not None:
            await outbound.finish(card.room, card.task_id, item.id,
                                  outbound_message.coordinator(family_agent(item.grant_family) or duet.ACTOR),
                                  status if status in outbound_message.OUTCOMES else outbound_message.FAILED)
    except Exception:
        log.exception("message to the owner %s: card journal failed", item.id)


async def _close(item: pending.Pending, status: str, message_id: int | None = None) -> None:
    await pending.settle(item.id, status, message_id)
    await _journal(item, status)


def _text(item: pending.Pending) -> str:
    text = item.text or ""
    again = REPEAT_NOTE + text
    return again if item.notice_message_id == pending.SHOWN_AGAIN and utf16_len(again) <= MAX_UNITS else text


def _linked(text: str) -> tuple[str, list[MessageEntity]]:
    plain, links = hidden_links(text)
    return plain, [MessageEntity(type="text_link", offset=at, length=size, url=url) for at, size, url in links]


async def _deliver(bot: Bot, owner_id: int, item: pending.Pending) -> None:
    try:
        if item.attachment_id:
            async with duet_media.materialize(item) as (path, meta):
                if not await pending.bot_file_ready(item):
                    await _journal(item, "failed")
                    return
                file = FSInputFile(path, filename=meta["filename"])
                caption, entities = _linked(item.text or "")
                options = {"caption_entities": entities} if entities else {}
                if meta["mode"] == "photo":
                    sent = await bot.send_photo(owner_id, file, caption=caption, parse_mode=None, **options)
                else:
                    sent = await bot.send_document(owner_id, file, caption=caption, parse_mode=None,
                                                   disable_content_type_detection=True, **options)
        else:
            text, entities = _linked(_text(item))
            if entities:
                sent = await bot.send_message(owner_id, text, parse_mode=None, entities=entities,
                                              link_preview_options=LinkPreviewOptions(is_disabled=True))
            else:
                sent = await bot.send_message(owner_id, text, parse_mode=None)
    except Denied:
        await _close(item, "rejected")
    except (TelegramNetworkError, TelegramServerError):
        # No answer, or a 5xx: Telegram may have shown it, so a resend could double it.
        log.warning("message to the owner %s: outcome unknown, not resent", item.id)
        await _close(item, "unknown")
    except TelegramBadRequest:
        log.warning("message to the owner %s: refused by Telegram", item.id)
        await _close(item, "failed")
    except TelegramAPIError as exc:
        log.warning("message to the owner %s waits: %s", item.id, type(exc).__name__)
        await own.untake(item.id)
    except Exception:
        log.warning("message to the owner %s: outcome unknown", item.id)
        await _close(item, "unknown")
    else:
        await _close(item, "sent", sent.message_id)


async def _recover(now: datetime) -> None:
    """The bot stopped between taking a message and its receipt: look into the chat, then repeat once."""
    for item in await pending.stuck(own.SENDING, now):
        if item.attachment_id:
            # A matching caption is not a receipt for the file. Never repeat an uncertain upload.
            await _close(item, "unknown")
            continue
        taken = item.decided_at or now
        # Telegram echoes visible labels. Older deliveries may still contain the original markup.
        source = _text(item)
        if number := await shown_since(taken, source, hidden_links(source)[0]):
            await _close(item, "sent", number)
        elif not await pending.requeue(item, own.QUEUED):
            await _close(item, "unknown")


async def deliver_queued(bot: Bot, owner_id: int) -> None:
    await _recover(utc_naive_now())
    for key in await own.queued():
        item = await own.take(key, owner_id)
        if item is None:
            continue
        if item.status != own.SENDING:
            log.warning("message to the owner %s not sent: %s", item.id, item.status)
            await _journal(item, item.status)
            continue
        await _deliver(bot, owner_id, item)
