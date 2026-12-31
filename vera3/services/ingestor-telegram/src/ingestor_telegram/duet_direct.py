"""Direct sends: only with telegram:send.direct, which the owner grants by its own checkbox.

No bot button, but the same fail-closed gate right before Telegram, a per-connector rate
limit, an audit row without text, a notice to the owner in Vera's bot for every send, and
the agent's request_id so a retry never sends twice.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from telethon import TelegramClient
from vera_shared import outgoing_editor
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_direct as notices
from vera_shared.db import duet_own as own_rows
from vera_shared.db import duet_pending as pending
from vera_shared.db import duet_usage as usage
from vera_shared.db.duet_grants import DuetGrant, family_may_send
from vera_shared.db.engine import get_session
from vera_shared.office import outbound, outbound_message
from vera_shared.office.intake_common import office_room
from vera_shared.telegram_text import MAX_UNITS, utf16_len

from ingestor_telegram import duet_dialogs as telegram
from ingestor_telegram import duet_own

log = logging.getLogger(__name__)
OPERATION = "send_direct"
MessageId = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


class SendDirect(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]
    text: Annotated[str, Field(min_length=1, max_length=MAX_UNITS)]
    reply_to: MessageId | None = None
    request_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{8,64}$")]
    # The Office card of this message: its journal gets who, to whom and when, never the text.
    task_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None

    @field_validator("text")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty text")
        if utf16_len(value) > MAX_UNITS:
            raise ValueError("text too long")
        return value


def last_check_for(token: str, grant: DuetGrant) -> Callable[[], Awaitable[None]]:
    """The bearer itself and its grant family must still hold the direct scope."""
    async def last_check() -> None:
        await usage.check_scope(token, OPERATION)
        async with get_session() as db:
            if not await family_may_send(db, grant.family_id, duet.DIRECT):
                raise usage.Denied(403, "revoked_before_send")
    return last_check


def _replay(claim: notices.Claim, chat_id: int) -> dict[str, Any]:
    """A repeated request_id never sends again; it reports what the first attempt did."""
    if not claim.same_payload:
        raise usage.Denied(409, "request_id_reused_with_other_message")
    if duet_own.is_owner(chat_id) and not claim.status.startswith("direct_"):
        return {"status": own_rows.public_status(claim.status), "chat_id": chat_id,
                "message_id": claim.message_id,
                "send_id": claim.id, "replayed": True}
    if claim.status in notices.DELIVERED_TO_CHAT:
        return {"status": "sent", "chat_id": chat_id, "message_id": claim.message_id,
                "send_id": claim.id, "owner_notice": notices.owner_notice(claim.status),
                "replayed": True}
    raise usage.Denied(409, "send_in_progress_or_unknown_check_history")


async def _after_telegram(audit_id: int, key: str, title: str, message_id: int) -> bool:
    """Telegram accepted it: a bookkeeping failure must not turn into a retry."""
    recorded = True
    for step in (lambda: usage.finish(audit_id, "sent", message_id),
                 lambda: notices.mark_sent(key, title, message_id)):
        try:
            await step()
        except Exception:
            log.exception("telegram_duet direct send %s: bookkeeping failed after send",
                          message_id)
            recorded = False
    return recorded


async def _journal(args: SendDirect, key: str, title: str, outcome: str,
                   message_id: int | None = None) -> None:
    if args.task_id is None:
        return
    try:
        await outbound.record_direct(
            office_room(), args.task_id, outbound_message.Message(
                key, pending.payload_hash(args.chat_id, None, args.text), "telegram", title),
            outbound_message.coordinator(duet.ACTOR), outcome,
            outbound_message.telegram_link(args.chat_id, message_id))
    except Exception:
        log.exception("telegram_duet direct send %s: card journal failed", message_id)


async def _to_owner(client: TelegramClient, token: str, grant: DuetGrant, claim: notices.Claim,
                    args: SendDirect, audit_id: int) -> dict[str, Any]:
    """Only queued here: Vera's bot delivers the text, the userbot sends nothing."""
    try:
        async with asyncio.timeout(25):
            await telegram.check_account(client)
        await last_check_for(token, grant)()
        await duet_own.journal(args.task_id, claim.id, args.chat_id, args.text, duet.ACTOR)
        await own_rows.queue(claim.id, duet_own.TITLE)
    except usage.Denied:
        await usage.finish(audit_id, "denied")
        await notices.release(claim.id)
        raise
    except Exception:
        log.exception("telegram_duet message to the owner was not queued")
        await usage.finish(audit_id, "failed")
        await duet_own.journal(args.task_id, claim.id, args.chat_id, args.text, duet.ACTOR, outbound_message.FAILED)
        await notices.release(claim.id)
        raise usage.Denied(502, "telegram_unavailable") from None
    await usage.finish(audit_id, "done")
    return {"status": "queued", "chat_id": args.chat_id, "message_id": None, "send_id": claim.id}


async def send_direct(client: TelegramClient, token: str, body: Any) -> dict[str, Any]:
    grant = await usage.check_scope(token, OPERATION)
    try:
        args = SendDirect.model_validate(body)
    except ValueError:
        raise usage.Denied(422, "invalid_arguments") from None
    own = duet_own.is_owner(args.chat_id)
    try:
        text = outgoing_editor.prepare(args.text, channel="telegram_user", markup="markdown",
                                       audience="owner" if own else "external", purpose="reply")
        if text != args.text:
            args = SendDirect.model_validate({**args.model_dump(), "text": text})
    except ValueError:
        raise usage.Denied(422, "check_https_links_and_telegram_length") from None
    if not notices.configured():
        raise usage.Denied(503, "owner_notice_unconfigured")
    if args.task_id:
        await duet_own.require_card(args.task_id)
    claim = await notices.claim(grant.client_id, grant.family_id, args.request_id,
                                args.chat_id, args.reply_to, args.text, whole=own)
    if not claim.fresh:
        return _replay(claim, args.chat_id)
    try:
        audit_id = await usage.reserve(token, OPERATION, args.chat_id)
    except usage.Denied:
        await notices.release(claim.id)
        raise
    if own:
        return await _to_owner(client, token, grant, claim, args, audit_id)
    try:
        await telegram.check_account(client)
        async with asyncio.timeout(25):
            message_id, title = await telegram.send_checked(
                client, args.chat_id, args.text, args.reply_to, last_check_for(token, grant))
    except usage.Denied:
        await usage.finish(audit_id, "denied")
        await notices.release(claim.id)
        raise
    except Exception:
        await usage.finish(audit_id, "unknown")
        await notices.mark_unknown(claim.id)
        await _journal(args, claim.id, "", outbound_message.UNKNOWN)
        raise usage.Denied(502, "telegram_unavailable_check_history") from None
    recorded = await _after_telegram(audit_id, claim.id, title, message_id)
    await _journal(args, claim.id, title, outbound_message.SENT, message_id)
    # Sent to the recipient is final here; the owner's notice is only queued until the bot
    # shows it, which telegram_send_status(send_id) reports as owner_notice=delivered.
    return {"status": "sent", "chat_id": args.chat_id, "message_id": message_id,
            "send_id": claim.id, "owner_notice": "queued" if recorded else "not_recorded"}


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
