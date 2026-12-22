"""Verify an urgent live private dialog without opening its history or changing its state."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from telethon import functions, types, utils
from vera_shared.db import react_rules
from vera_shared.telegram_react import settings, urgent
from vera_shared.telegram_react.match import Incoming, match
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)


async def private_proof(client: Any, msg: Any, chat: Any, sender: Any, owner: int) -> dict[str, int]:
    """Only live ingestion may add the proof. An unavailable check must not stop ingestion."""
    if not settings.enabled() or not isinstance(chat, types.User) or not isinstance(sender, types.User):
        return {}
    if (sender.id != chat.id or sender.id in (owner, 777000) or sender.is_self or chat.is_self
            or sender.bot or chat.bot or sender.deleted or chat.deleted
            or getattr(msg, "out", True) or getattr(msg, "via_bot_id", None)
            or getattr(msg, "fwd_from", None) or not msg.date or not msg.id):
        return {}
    text = (msg.message or "")[:8000]
    at = msg.date.replace(tzinfo=None)
    if not urgent.urgent_text(text) or at < utc_naive_now() - timedelta(minutes=5):
        return {}
    try:
        async with asyncio.timeout(3):
            candidate = Incoming(0, chat.id, "private", "", sender.id, "", text, at, "received")
            rule = match(await react_rules.enabled_rules(), candidate)
            if not rule or rule.instructions != settings.URGENT_PRIVATE:
                return {}
            if not await urgent.personal(chat.id, text):
                return {}
            peer = types.InputDialogPeer(utils.get_input_peer(chat))
            response = await client(functions.messages.GetPeerDialogsRequest([peer]))
            for dialog in response.dialogs:
                if (isinstance(dialog, types.Dialog) and isinstance(dialog.peer, types.PeerUser)
                        and dialog.peer.user_id == chat.id and dialog.top_message
                        and dialog.folder_id in (None, 0)):
                    return {"urgent_private_rule": rule.id}
    except Exception:
        log.warning("telegram react: private dialog check unavailable")
    return {}
