"""Operations on dialogs of the connected Telegram account."""
from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from typing import Any

from telethon import TelegramClient
from vera_shared import telegram_duet as duet
from vera_shared.db.duet_usage import Denied
from vera_shared.office.policy.action import GuardAction, GuardFacts
from vera_shared.office.policy.service import check_action


async def check_account(client: TelegramClient) -> None:
    expected = os.getenv("OWNER_TELEGRAM_ID", "")
    if not expected.isdecimal() or int(expected) <= 0:
        raise Denied(503, "owner_account_unconfigured")
    me = await client.get_me()
    if me is None or me.id != int(expected):
        raise Denied(403, "wrong_telegram_account")


async def dialogs(client: TelegramClient, limit: int, after: int | None,
                  query: str | None) -> dict[str, Any]:
    rows = []
    for_query = (query or "").casefold()
    async for dialog in client.iter_dialogs():
        if after is not None:
            if dialog.id == after:
                after = None
            continue
        if for_query not in (dialog.name or "").casefold():
            continue
        if len(rows) == limit:
            return {"dialogs": rows, "next_chat_id": rows[-1]["chat_id"]}
        rows.append({"chat_id": dialog.id, "title": dialog.name})
    return {"dialogs": rows, "next_chat_id": None}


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


async def history(client: TelegramClient, chat_id: int, limit: int, before: int) -> dict[str, Any]:
    dialog = await _dialog(client, chat_id)
    rows = [_message(m) async for m in client.iter_messages(
        dialog.input_entity, limit=limit + 1, offset_id=before)]
    return {"messages": rows[:limit],
            "next_before_id": rows[limit - 1]["id"] if len(rows) > limit else None}


async def search(client: TelegramClient, query: str, chat_id: int | None,
                 limit: int) -> dict[str, Any]:
    if chat_id is not None:
        dialog = await _dialog(client, chat_id)
        return {"messages": [_message(m) async for m in client.iter_messages(
            dialog.input_entity, search=query, limit=limit)]}
    own = {d.id async for d in client.iter_dialogs()}
    rows = []
    # Public results can precede matches from the owner's dialogs.
    async for message in client.iter_messages(None, search=query, limit=None):
        if message.chat_id in own:
            rows.append(_message(message))
        if len(rows) == limit:
            break
    return {"messages": rows}


async def preview(client: TelegramClient, chat_id: int) -> dict[str, Any]:
    dialog = await _dialog(client, chat_id)
    return {"chat_id": chat_id, "chat_title": dialog.name}


async def send_approved(client: TelegramClient, chat_id: int, text: str, reply_to: int | None,
                        last_check: Callable[[], Awaitable[None]]) -> int:
    """Send what the owner approved with the bot button; returns the new message id."""
    message_id, _ = await send_checked(client, chat_id, text, reply_to, last_check)
    return message_id


async def send_checked(client: TelegramClient, chat_id: int, text: str, reply_to: int | None,
                       last_check: Callable[[], Awaitable[None]]) -> tuple[int, str]:
    """Existing dialog, Office policy, then last_check right before Telegram: (id, chat title)."""
    dialog = await _dialog(client, chat_id)
    decision = await check_action(GuardAction(
        kind="send_message", actor=duet.ACTOR, facts=GuardFacts(live_send=True, trust_class="agent")))
    if not decision.allowed:
        raise Denied(403, "send_blocked_by_policy")
    # Dialog lookup and policy can outlive a revoke or the TTL: re-check with nothing in between.
    await last_check()
    message = await client.send_message(dialog.input_entity, text, reply_to=reply_to,
                                        parse_mode=None, link_preview=False)
    return int(message.id), str(dialog.name or "")
