"""Direct sends: only with telegram:send.direct, which the owner grants by its own checkbox.

No bot button, but the same fail-closed gate right before Telegram, a per-connector rate
limit, an audit row without text, and a notice to the owner in Vera's bot for every send.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from telethon import TelegramClient
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_direct as notices
from vera_shared.db import duet_usage as usage
from vera_shared.db.duet_grants import DuetGrant, family_may_send
from vera_shared.db.engine import get_session

from ingestor_telegram import duet_dialogs as telegram

log = logging.getLogger(__name__)
OPERATION = "send_direct"
MessageId = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


class SendDirect(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]
    text: Annotated[str, Field(min_length=1, max_length=4096)]
    reply_to: MessageId | None = None

    @field_validator("text")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty text")
        return value


def last_check_for(token: str, grant: DuetGrant) -> Callable[[], Awaitable[None]]:
    """The bearer itself and its grant family must still hold the direct scope."""
    async def last_check() -> None:
        await usage.check_scope(token, OPERATION)
        async with get_session() as db:
            if not await family_may_send(db, grant.family_id, duet.DIRECT):
                raise usage.Denied(403, "revoked_before_send")
    return last_check


async def _notify(grant: DuetGrant, args: SendDirect, title: str, message_id: int) -> bool:
    try:
        await notices.record_notice(grant.client_id, grant.family_id, args.chat_id, title,
                                    args.reply_to, args.text, message_id)
    except Exception:
        # Already sent: a retry would send twice, so report success and flag the notice.
        log.exception("telegram_duet direct send %s: owner notice not recorded", message_id)
        return False
    return True


async def send_direct(client: TelegramClient, token: str, body: Any) -> dict[str, Any]:
    grant = await usage.check_scope(token, OPERATION)
    try:
        args = SendDirect.model_validate(body)
    except ValueError:
        raise usage.Denied(422, "invalid_arguments") from None
    if not notices.configured():
        raise usage.Denied(503, "owner_notice_unconfigured")
    audit_id = await usage.reserve(token, OPERATION, args.chat_id)
    try:
        await telegram.check_account(client)
        async with asyncio.timeout(25):
            message_id, title = await telegram.send_checked(
                client, args.chat_id, args.text, args.reply_to, last_check_for(token, grant))
    except usage.Denied:
        await usage.finish(audit_id, "denied")
        raise
    except Exception:
        await usage.finish(audit_id, "unknown")
        raise usage.Denied(502, "telegram_unavailable_check_history") from None
    await usage.finish(audit_id, "sent", message_id)
    return {"status": "sent", "chat_id": args.chat_id, "message_id": message_id,
            "owner_notified": await _notify(grant, args, title, message_id)}


def router(client: TelegramClient) -> APIRouter:
    routes = APIRouter()

    @routes.post("/duet/send_direct", include_in_schema=False)
    async def send(request: Request) -> dict[str, Any]:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(401, "invalid_grant")
        try:
            try:
                body = await request.json()
            except ValueError:
                raise usage.Denied(422, "invalid_arguments") from None
            return await send_direct(client, token, body)
        except usage.Denied as exc:
            log.info("telegram_duet send_direct: %s", exc.reason)
            raise HTTPException(exc.status, exc.reason) from None

    return routes
