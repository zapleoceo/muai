"""Send a reply draft the owner approved in Vera's bot, once, to the chat it was made for."""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from telethon import TelegramClient
from vera_shared.db import duet_pending
from vera_shared.db import react_drafts as drafts
from vera_shared.db.duet_usage import Denied

from ingestor_telegram import duet_dialogs as telegram

log = logging.getLogger(__name__)


class ReactExecute(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class _Voided(Denied):
    def __init__(self, status_name: str) -> None:
        super().__init__(409, f"{status_name}_before_send")
        self.status_name = status_name


def _approval_ok(header: str | None) -> bool:
    secret = os.environ.get("DUET_APPROVAL_SECRET", "")
    return bool(secret) and hmac.compare_digest(header or "", secret)


async def _settle(item: drafts.Draft, status: str, message_id: int | None = None) -> None:
    await drafts.settle(item.id, status, message_id)
    await drafts.record_send(item, status, message_id)


async def execute_draft(client: TelegramClient, draft_id: str) -> dict[str, Any]:
    """Every outcome clears the text; the chat is the one stored with the draft."""
    item = await drafts.take_approved(draft_id)
    if item is None:
        raise Denied(409, "not_approved")
    try:
        whole = duet_pending.intact(item)
    except duet_pending.SecretMissing:
        whole = False
    if not whole:
        await _settle(item, "rejected")
        raise Denied(409, "draft_tampered")

    async def last_check() -> None:
        voided = await drafts.final_check(item.id)
        if voided is not None:
            raise _Voided(voided)

    try:
        await telegram.check_account(client)
        async with asyncio.timeout(25):
            message_id, _ = await telegram.send_checked(client, item.chat_id, item.text or "",
                                                        item.reply_to, last_check)
    except Denied as exc:
        await _settle(item, exc.status_name if isinstance(exc, _Voided) else "failed")
        raise exc from None
    except Exception:
        await _settle(item, "unknown")
        raise Denied(502, "telegram_unavailable_check_history") from None
    await _settle(item, "sent", message_id)
    return {"draft_id": item.id, "status": "sent", "message_id": message_id}


def router(client: TelegramClient) -> APIRouter:
    routes = APIRouter()

    # Registered before /duet/{operation}, which would otherwise claim the path.
    @routes.post("/duet/react_execute", include_in_schema=False)
    async def react_execute(request: Request) -> dict[str, Any]:
        if not _approval_ok(request.headers.get("x-duet-approval")):
            raise HTTPException(401, "approval_secret_required")
        try:
            args = ReactExecute.model_validate(await request.json())
        except ValueError:
            raise HTTPException(422, "invalid_arguments") from None
        try:
            return await execute_draft(client, args.draft_id)
        except Denied as exc:
            log.info("telegram_react execute: %s", exc.reason)
            raise HTTPException(exc.status, exc.reason) from None

    return routes
