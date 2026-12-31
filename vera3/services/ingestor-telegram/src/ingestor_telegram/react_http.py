"""Put a reply draft into the input field of the chat a message came from; never send it.

The owner sends it himself from his own Telegram app. An owner's own unsent draft in
that chat is never overwritten. Nothing here reads history or marks anything read.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from telethon import TelegramClient
from telethon.tl.functions.messages import SaveDraftRequest
from telethon.tl.types import InputReplyToMessage
from vera_shared.db import react_rules
from vera_shared.db.duet_usage import Denied
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.telegram_react.match import incoming_from_event, match

from ingestor_telegram import duet_dialogs as telegram

log = logging.getLogger(__name__)
DRAFT_CHARS = 4096
MessageId = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


class ReactDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: Annotated[int, Field(strict=True, ge=1)]
    event_id: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
    chat_id: Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]
    reply_to: MessageId | None = None
    text: Annotated[str, Field(min_length=1, max_length=DRAFT_CHARS)]

    @field_validator("text")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty text")
        return value


def _approval_ok(header: str | None) -> bool:
    secret = os.environ.get("DUET_APPROVAL_SECRET", "")
    return bool(secret) and hmac.compare_digest(header or "", secret)


async def _rule_live(args: ReactDraft) -> bool:
    """Rebuild the incoming message locally and verify the destination and winning rule."""
    async with get_session() as db:
        event = await db.get(EventRow, args.event_id)
    if event is None or (event.metadata_ or {}).get("msg_id") != args.reply_to:
        return False
    incoming = incoming_from_event(event)
    if incoming is None or incoming.chat_id != args.chat_id:
        return False
    rule = match(await react_rules.enabled_rules(), incoming)
    return rule is not None and rule.id == args.rule_id and rule.action == "draft" and rule.allow_llm


async def write_draft(client: TelegramClient, args: ReactDraft) -> str:
    """"draft_saved", or "owner_draft_kept" when the owner already has a draft there."""
    if not await _rule_live(args):
        raise Denied(409, "rule_inactive")
    await telegram.check_account(client)
    dialog = await telegram.find_dialog(client, args.chat_id)
    draft = getattr(dialog, "draft", None)
    if draft is not None and not draft.is_empty:
        return "owner_draft_kept"
    # The rule can be switched off while dialogs are listed: check again with nothing between.
    if not await _rule_live(args):
        raise Denied(409, "rule_inactive")
    reply_to = InputReplyToMessage(args.reply_to) if args.reply_to else None
    text, links = telegram.linked(args.text)
    await client(SaveDraftRequest(peer=dialog.input_entity, message=text, entities=links.get("formatting_entities"),
                                  no_webpage=True, reply_to=reply_to))
    return "draft_saved"


def router(client: TelegramClient) -> APIRouter:
    routes = APIRouter()

    # Registered before /duet/{operation}, which would otherwise claim the path.
    @routes.post("/duet/react_draft", include_in_schema=False)
    async def react_draft(request: Request) -> dict[str, Any]:
        if not _approval_ok(request.headers.get("x-duet-approval")):
            raise HTTPException(401, "approval_secret_required")
        try:
            args = ReactDraft.model_validate(await request.json())
        except ValueError:
            raise HTTPException(422, "invalid_arguments") from None
        try:
            async with asyncio.timeout(25):
                return {"status": await write_draft(client, args)}
        except Denied as exc:
            log.info("telegram_react draft: %s", exc.reason)
            raise HTTPException(exc.status, exc.reason) from None
        except Exception as exc:
            # Telegram's error text may quote the draft; keep only the type.
            log.warning("telegram_react draft: telegram failed: %s", type(exc).__name__)
            raise HTTPException(502, "telegram_unavailable") from None

    return routes
