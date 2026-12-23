"""Deliver what an agent wrote to the owner himself: as it is, no buttons, at most once."""
from __future__ import annotations

import logging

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


async def _deliver(bot: Bot, owner_id: int, item: pending.Pending) -> None:
    try:
        sent = await bot.send_message(owner_id, item.text or "", parse_mode=None)
    except (TelegramNetworkError, TelegramServerError):
        # No answer, or a 5xx: Telegram may have shown it, so a resend could double it.
        log.warning("message to the owner %s: outcome unknown, not resent", item.id)
        await _close(item, "unknown")
    except TelegramBadRequest:
        log.warning("message to the owner %s: refused by Telegram", item.id)
        await _close(item, "failed")
    except TelegramAPIError:
        await own.untake(item.id)
        raise
    except Exception:
        await _close(item, "unknown")
        raise
    else:
        await _close(item, "sent", sent.message_id)


async def deliver_queued(bot: Bot, owner_id: int) -> None:
    for key in await own.queued():
        item = await own.take(key, owner_id)
        if item is None:
            continue
        if item.status != own.SENDING:
            log.warning("message to the owner %s not sent: %s", item.id, item.status)
            await _journal(item, item.status)
            continue
        await _deliver(bot, owner_id, item)
