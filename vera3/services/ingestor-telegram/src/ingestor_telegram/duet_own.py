"""A message to the owner himself: queued for Vera's bot, never sent as him by the userbot."""
from __future__ import annotations

import logging
import os
from typing import Any

from vera_shared.db import duet_pending as pending
from vera_shared.db.duet_usage import Denied
from vera_shared.office import outbound, outbound_journal, outbound_message
from vera_shared.office.intake_common import office_room

log = logging.getLogger(__name__)
TITLE = "Владелец"
NEXT = ("This one is for the owner himself: Vera's Telegram bot is about to deliver the message as prepared, "
        "without buttons. Do not repeat it; poll telegram_send_status.")


def is_owner(chat_id: int) -> bool:
    return chat_id > 0 and os.getenv("OWNER_TELEGRAM_ID", "") == str(chat_id)


def preview(chat_id: int) -> dict[str, Any]:
    return {"chat_id": chat_id, "chat_title": TITLE, "to_bot": False}


async def require_card(task_id: str) -> None:
    if not await outbound_journal.exists(office_room(), task_id):
        raise Denied(404, "task_not_found")


async def journal(task_id: str | None, key: str, chat_id: int, text: str, agent: str,
                  step: str = outbound_message.STARTED, *, attachment_id: str | None = None) -> None:
    """The card gets the action without the text, before the bot can see the row and add the outcome."""
    if task_id is None:
        return
    try:
        await outbound.record_direct(
            office_room(), task_id, outbound_message.Message(
                key, pending.payload_hash(chat_id, None, text, attachment_id), "telegram", TITLE),
            outbound_message.coordinator(agent), step)
    except Exception:
        log.exception("telegram_duet message to the owner: card journal failed")
