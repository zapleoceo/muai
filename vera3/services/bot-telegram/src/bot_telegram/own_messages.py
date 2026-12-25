"""Deliver what an agent wrote to the owner himself: as it is, no buttons.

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
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_own as own
from vera_shared.db import duet_pending as pending
from vera_shared.hub.telegram import family_agent
from vera_shared.office import outbound
from vera_shared.owner_mail.policy import Topic, may_send
from vera_shared.telegram_text import MAX_UNITS, utf16_len
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.chat_echo import shown_since
from vera_shared.voice_help.send_policy import REPEAT_NOTE

log = logging.getLogger(__name__)


async def _journal(item: pending.Pending, status: str) -> None:
    """The outcome in the card, if there is one. A failed write never turns into a second send."""
    try:
        card = await outbound.find(item.id)
        if card is not None:
            await outbound.finish(card.room, card.task_id, item.id,
                                  outbound.coordinator(family_agent(item.grant_family) or duet.ACTOR),
                                  status if status in outbound.OUTCOMES else outbound.FAILED)
    except Exception:
        log.exception("message to the owner %s: card journal failed", item.id)


async def _close(item: pending.Pending, status: str, message_id: int | None = None) -> None:
    await pending.settle(item.id, status, message_id)
    await _journal(item, status)


def _text(item: pending.Pending) -> str:
    text = item.text or ""
    again = REPEAT_NOTE + text
    return again if item.notice_message_id == pending.SHOWN_AGAIN and utf16_len(again) <= MAX_UNITS else text


async def _deliver(bot: Bot, owner_id: int, item: pending.Pending) -> None:
    try:
        sent = await bot.send_message(owner_id, _text(item), parse_mode=None)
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
        log.exception("message to the owner %s: outcome unknown", item.id)
        await _close(item, "unknown")
    else:
        await _close(item, "sent", sent.message_id)


async def _recover(now: datetime) -> None:
    """The bot stopped between taking a message and its receipt: look into the chat, then repeat once."""
    for item in await pending.stuck(own.SENDING, now):
        taken = item.decided_at or now
        if number := await shown_since(taken, item.text or ""):
            await _close(item, "sent", number)
        elif not await pending.requeue(item, own.QUEUED):
            await _close(item, "unknown")


async def deliver_queued(bot: Bot, owner_id: int) -> None:
    await _recover(utc_naive_now())
    for key in await own.queued():
        waiting = await pending.get(key)
        # An answer to the owner's own message goes at once, everything else waits for the morning.
        topic = Topic.ANSWER if waiting and waiting.reply_to else Topic.AGENT_MESSAGE
        if not may_send(topic, utc_naive_now()):
            continue
        item = await own.take(key, owner_id)
        if item is None:
            continue
        if item.status != own.SENDING:
            log.warning("message to the owner %s not sent: %s", item.id, item.status)
            await _journal(item, item.status)
            continue
        await _deliver(bot, owner_id, item)
