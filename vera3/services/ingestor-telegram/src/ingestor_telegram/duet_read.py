"""Operations that never send: chats, search, history, a file, the prepare preview and the status."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel
from telethon import TelegramClient
from vera_shared.db import duet_usage as usage
from vera_shared.db.duet_grants import DuetGrant

from ingestor_telegram import duet_dialogs as telegram
from ingestor_telegram import duet_file, duet_own, duet_send_state
from ingestor_telegram.duet_pages import DialogPages
from ingestor_telegram.duet_requests import (
    Chats,
    History,
    Prepare,
    Scheduled,
    Search,
    Status,
)


async def answer(client: TelegramClient, args: BaseModel, pages: DialogPages,
                 grant: DuetGrant) -> dict[str, Any]:
    owner = await telegram.check_account(client)
    if isinstance(args, Chats):
        result = await telegram.dialogs(pages, owner, grant, args.limit, args.after_chat_id,
                                        args.query, args.cursor)
    elif isinstance(args, Scheduled):
        result = await telegram.scheduled(client, args.chat_id)
    elif isinstance(args, Search):
        result = await telegram.search(pages, owner, grant, args.query, args.chat_id,
                                       args.limit, args.cursor)
    else:
        result = None
    if result is not None:
        if await telegram.check_account(client) != owner:
            raise usage.Denied(403, "wrong_telegram_account")
        return result
    if isinstance(args, History):
        return await telegram.history(client, args.chat_id, args.limit, args.before_id)
    if isinstance(args, duet_file.ReadFile):
        return await duet_file.read(client, args)
    if isinstance(args, Prepare):
        if duet_own.is_owner(args.chat_id):
            return duet_own.preview(args.chat_id)
        return await telegram.preview(client, args.chat_id, args.reply_to)
    if isinstance(args, Status):
        return await duet_send_state.status(args.pending_id, grant)
    raise ValueError("unknown operation")
