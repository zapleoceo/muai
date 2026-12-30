"""Отправка через служебный endpoint: секрет сервиса и предел Telegram 4096."""
from __future__ import annotations

import hmac
from typing import Any

MAX_TEXT = 4096


def check_send_request(
    secret_header: str | None,
    chat_id: Any,
    text: Any,
    *,
    send_secret: str,
) -> tuple[int, str] | None:
    """Return (http_status, reason) to refuse, or None when the send may go."""
    if not send_secret or not hmac.compare_digest(secret_header or "", send_secret):
        return 401, "X-Send-Secret required"
    cid = str(chat_id or "").strip()
    try:
        int(cid)
    except ValueError:
        return 400, "chat_id must be an integer"
    if not isinstance(text, str) or not text.strip():
        return 400, "text is empty"
    if len(text) > MAX_TEXT:
        return 400, f"text longer than {MAX_TEXT}"
    return None


async def send_to_chat(client: Any, chat_id: int, text: str) -> int:
    """Send ``text`` to ``chat_id``; returns the new message id.

    StringSession keeps no entity cache across restarts, so ``get_entity`` by
    a bare id can fail with "Could not find the input entity" — fall back to
    walking the dialog list, which also warms the cache.
    """
    try:
        entity = await client.get_entity(chat_id)
    except ValueError:
        entity = None
        async for d in client.iter_dialogs():
            if d.id == chat_id:
                entity = d.entity
                break
        if entity is None:
            raise LookupError(f"chat {chat_id} not found among dialogs") from None
    msg = await client.send_message(entity, text)
    return int(msg.id)
