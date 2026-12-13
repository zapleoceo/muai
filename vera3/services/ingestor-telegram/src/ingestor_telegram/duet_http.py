"""Private userbot adapter. Each action independently validates the original OAuth bearer."""
from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from telethon import TelegramClient
from vera_shared.db import duet_confirm as confirm
from vera_shared.db import duet_usage as usage

from ingestor_telegram import duet_dialogs as telegram

log = logging.getLogger(__name__)
Peer = Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]
Limit = Annotated[int, Field(strict=True, ge=1, le=50)]
Query = Annotated[str, Field(min_length=1, max_length=256)]
Operation = Literal["chats", "history", "search", "prepare", "send"]
MessageId = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Chats(_Arguments):
    limit: Limit = 30
    after_chat_id: Peer | None = None
    query: Query | None = None


class _History(_Arguments):
    chat_id: Peer
    limit: Limit = 30
    before_id: Annotated[int, Field(strict=True, ge=0, le=2_147_483_647)] = 0


class _Search(_Arguments):
    query: Query
    chat_id: Peer | None = None
    limit: Limit = 30


class _Prepare(_Arguments):
    chat_id: Peer
    text: Annotated[str, Field(min_length=1, max_length=4000)]
    reply_to: MessageId | None = None

    @field_validator("text")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty text")
        return value


class _Send(_Prepare):
    confirm_id: Annotated[str, Field(min_length=16, max_length=128)]


_MODELS = {"chats": _Chats, "history": _History, "search": _Search, "prepare": _Prepare,
           "send": _Send}


async def _execute(client: TelegramClient, args: _Arguments, token: str) -> dict[str, Any]:
    await telegram.check_account(client)
    if isinstance(args, _Chats):
        return await telegram.dialogs(client, args.limit, args.after_chat_id, args.query)
    if isinstance(args, _History):
        return await telegram.history(client, args.chat_id, args.limit, args.before_id)
    if isinstance(args, _Search):
        return await telegram.search(client, args.query, args.chat_id, args.limit)
    if isinstance(args, _Send):
        return await telegram.send(client, args.chat_id, args.text, args.reply_to, token)
    if isinstance(args, _Prepare):
        return await telegram.preview(client, args.chat_id)
    raise ValueError("unknown operation")


async def _armed(audit_id: int, args: _Prepare, preview: dict[str, Any]) -> dict[str, Any]:
    confirm_id, expires = await confirm.arm(audit_id, args.chat_id, args.reply_to, args.text)
    return {"confirm_id": confirm_id, "expires_at": expires.isoformat() + "Z",
            "preview": {**preview, "reply_to": args.reply_to, "text": args.text}}


def router(client: TelegramClient) -> APIRouter:
    routes = APIRouter()

    @routes.post("/duet/{operation}", include_in_schema=False)
    async def perform(operation: Operation, request: Request) -> dict[str, Any]:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(401, "invalid_grant")
        try:
            await usage.check_scope(token, operation)
            try:
                args = _MODELS[operation].model_validate(await request.json())
            except ValueError:
                raise usage.Denied(422, "invalid_arguments") from None
            sending = isinstance(args, _Send)
            audit_id = await usage.reserve(token, operation, getattr(args, "chat_id", None),
                                           confirm.confirm_hash(args.confirm_id) if sending else None)
            if sending:
                try:
                    await confirm.consume(args.confirm_id, args.chat_id, args.reply_to, args.text)
                except usage.Denied:
                    await usage.finish(audit_id, "denied")
                    raise
            try:
                async with asyncio.timeout(25):
                    result = await _execute(client, args, token)
                    if not sending:
                        await usage.check_scope(token, operation)
            except usage.Denied:
                await usage.finish(audit_id, "denied")
                raise
            except Exception:
                # Telegram's exception or HTTP validation payload may contain the message.
                if sending:
                    await usage.finish(audit_id, "unknown")
                    raise usage.Denied(502, "telegram_unavailable_check_history") from None
                await usage.finish(audit_id, "failed")
                raise usage.Denied(502, "telegram_unavailable") from None
            if isinstance(args, _Prepare) and not sending:
                return await _armed(audit_id, args, result)
            await usage.finish(audit_id, "done", result.get("message_id"))
            return result
        except usage.Denied as exc:
            log.info("telegram_duet %s: %s", operation, exc.reason)
            raise HTTPException(exc.status, exc.reason) from None

    return routes
