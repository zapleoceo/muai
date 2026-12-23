"""A message to the owner himself: Vera's bot passes it on, with no approval and no send as him."""
from __future__ import annotations

import os
from typing import Any

from vera_shared.db import duet_direct as notices
from vera_shared.db import duet_pending as pending

TITLE = "Владелец"
NEXT = ("It is for the owner himself: Vera's Telegram bot delivers the text as it is, no approval is "
        "needed; poll telegram_send_status.")


def is_owner(chat_id: int) -> bool:
    return chat_id > 0 and os.getenv("OWNER_TELEGRAM_ID", "") == str(chat_id)


def preview(chat_id: int) -> dict[str, Any]:
    return {"chat_id": chat_id, "chat_title": TITLE, "to_bot": False}


def state(status: str, message_id: int | None) -> dict[str, Any]:
    """`message_id` is the bot's own message, known once it is delivered."""
    return {"status": notices.own_status(status), "message_id": message_id}


def view(item: pending.Pending) -> dict[str, Any]:
    return {"pending_id": item.id, **state(item.status, item.notice_message_id)}
