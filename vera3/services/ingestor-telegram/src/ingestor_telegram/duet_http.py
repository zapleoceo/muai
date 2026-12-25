"""Private userbot adapter. Each action independently validates the original OAuth bearer."""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from telethon import TelegramClient
from vera_shared import telegram_duet as duet
from vera_shared.auth import internal_secret_ok
from vera_shared.db import duet_direct as direct
from vera_shared.db import duet_own as own
from vera_shared.db import duet_pending as pending
from vera_shared.db import duet_usage as usage
from vera_shared.db.duet_grants import DuetGrant
from vera_shared.hub.telegram import family_agent
from vera_shared.telegram_text import utf16_len

from ingestor_telegram import duet_check, duet_file, duet_own
from ingestor_telegram import duet_dialogs as telegram
from ingestor_telegram.duet_pages import DialogPages

log = logging.getLogger(__name__)
Peer = Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]
Limit = Annotated[int, Field(strict=True, ge=1, le=50)]
Query = Annotated[str, Field(min_length=1, max_length=256)]
Cursor = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Operation = Literal["chats", "history", "search", "prepare", "status", "check", "file"]
PREPARE_UNITS = 3500
MessageId = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


_NEXT = "The owner approves or cancels in Vera's Telegram bot; poll telegram_send_status."
_NEXT_CHECK = ("Ask the other coordinator (DOT or Claude Duet) in the card to call telegram_send_check "
               "with this pending_id. The server sends once after his ok; poll telegram_send_status.")


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Chats(_Arguments):
    cursor: Cursor | None = None
    limit: Limit = 30
    after_chat_id: Peer | None = None
    query: Query | None = None


class _History(_Arguments):
    chat_id: Peer
    limit: Limit = 30
    before_id: Annotated[int, Field(strict=True, ge=0, le=2_147_483_647)] = 0


class _Search(_Arguments):
    cursor: Cursor | None = None
    query: Query
    chat_id: Peer | None = None
    limit: Limit = 30


class _Prepare(_Arguments):
    chat_id: Peer
    # The bot's preview adds a header and must fit Telegram's 4096-character message.
    text: Annotated[str, Field(min_length=1, max_length=PREPARE_UNITS)]
    reply_to: MessageId | None = None
    # Hub path only: a retry with the same request_id returns the first pending send.
    request_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{8,64}$")] | None = None
    # Hub path only: the Office card this message belongs to.
    task_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None

    @field_validator("text")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty text")
        if utf16_len(value) > PREPARE_UNITS:
            raise ValueError("text too long")
        return value


class _Status(_Arguments):
    pending_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


_MODELS = {"chats": _Chats, "history": _History, "search": _Search, "prepare": _Prepare,
           "status": _Status, "check": duet_check.CheckSend, "file": duet_file.ReadFile}


async def _execute(client: TelegramClient, args: BaseModel, pages: DialogPages,
                   grant: DuetGrant) -> dict[str, Any]:
    owner = await telegram.check_account(client)
    if isinstance(args, _Chats):
        result = await telegram.dialogs(pages, owner, grant, args.limit, args.after_chat_id,
                                        args.query, args.cursor)
    elif isinstance(args, _Search):
        result = await telegram.search(pages, owner, grant, args.query, args.chat_id,
                                       args.limit, args.cursor)
    else:
        result = None
    if result is not None:
        if await telegram.check_account(client) != owner:
            raise usage.Denied(403, "wrong_telegram_account")
        return result
    if isinstance(args, _History):
        return await telegram.history(client, args.chat_id, args.limit, args.before_id)
    if isinstance(args, duet_file.ReadFile):
        return await duet_file.read(client, args)
    if isinstance(args, _Prepare):
        if duet_own.is_owner(args.chat_id):
            return duet_own.preview(args.chat_id)
        return await telegram.preview(client, args.chat_id, args.reply_to)
    if isinstance(args, _Status):
        return await _status(args.pending_id, grant)
    raise ValueError("unknown operation")


def _view(item: pending.Pending) -> dict[str, Any]:
    if item.status.startswith("direct_"):
        return {"pending_id": item.id, "status": direct.send_view(item.status),
                "message_id": item.message_id, "owner_notice": direct.owner_notice(item.status)}
    return {"pending_id": item.id, "status": own.public_status(item.status),
            "expires_at": item.expires_at.isoformat() + "Z", "message_id": item.message_id}


async def _status(pending_id: str, grant: DuetGrant) -> dict[str, Any]:
    item = await pending.get(pending_id)
    if item is None or item.client_id != duet.pinned_client():
        raise usage.Denied(404, "pending_not_found")
    # A hub send is visible only to the hub agent that prepared it, and never to the OAuth connector.
    owner, caller = family_agent(item.grant_family), family_agent(grant.family_id)
    if (owner or caller) and owner != caller:
        raise usage.Denied(404, "pending_not_found")
    return _view(item)


def _next(item: pending.Pending) -> str:
    if duet_own.is_owner(item.chat_id):
        return duet_own.NEXT
    return _NEXT_CHECK if item.status == pending.CHECKING else _NEXT


async def _queued(args: _Prepare, preview: dict[str, Any], family: str) -> dict[str, Any]:
    to_bot = preview.pop("to_bot")
    status = "pending"
    try:
        if duet_own.is_owner(args.chat_id):
            status = own.QUEUED
            if args.task_id:
                await duet_own.require_card(args.task_id)
                await duet_own.journal(args.task_id, pending.prepare_key(family, args.request_id),
                                       args.chat_id, args.text, family_agent(family) or duet.ACTOR)
        elif args.task_id and await duet_check.tie_to_card(
                args.task_id, pending.prepare_key(family, args.request_id),
                args.chat_id, args.text, preview["chat_title"], family_agent(family), to_bot):
            status = pending.CHECKING
        item = await pending.create(duet.pinned_client(), family, args.chat_id,
                                    preview["chat_title"], args.reply_to, args.text,
                                    args.request_id, status=status)
    except pending.SecretMissing:
        raise usage.Denied(503, "owner_approval_unconfigured") from None
    except pending.RequestIdReused:
        raise usage.Denied(409, "request_id_reused") from None
    return {**_view(item), "preview": {**preview, "reply_to": args.reply_to, "text": args.text},
            "next": _next(item)}


async def _replayed(args: _Prepare, family: str) -> dict[str, Any] | None:
    """The first answer to this request_id, found before any quota is spent."""
    if args.request_id is None:
        return None
    try:
        item = await pending.get(pending.prepare_key(family, args.request_id))
        if item is None:
            return None
        pending.same_request(item, args.chat_id, args.reply_to, args.text)
    except pending.SecretMissing:
        raise usage.Denied(503, "owner_approval_unconfigured") from None
    except pending.RequestIdReused:
        raise usage.Denied(409, "request_id_reused") from None
    preview = {"chat_id": item.chat_id, "chat_title": item.chat_title, "reply_to": item.reply_to,
               "text": args.text}
    return {**_view(item), "preview": preview, "next": _next(item)}


class _Voided(usage.Denied):
    def __init__(self, status_name: str) -> None:
        super().__init__(409, f"{status_name}_before_send")
        self.status_name = status_name


def _approval_ok(header: str | None) -> bool:
    secret = os.environ.get("DUET_APPROVAL_SECRET", "")
    return bool(secret) and hmac.compare_digest(header or "", secret)


async def execute_approved(client: TelegramClient, pending_id: str) -> dict[str, Any]:
    """Send one row approved by the owner or by a recorded check; every outcome clears its text."""
    item = await pending.take_approved(pending_id)
    if item is None:
        raise usage.Denied(409, "not_approved_or_revoked")
    try:
        unbound = item.client_id != duet.pinned_client() or not pending.intact(item)
    except pending.SecretMissing:
        unbound = True
    if unbound:
        await pending.settle(item.id, "rejected")
        await usage.record_owner_send(item.chat_id, item.id, "rejected", None)
        raise usage.Denied(409, "pending_tampered_or_unbound")
    try:
        card = await duet_check.begin(item)
    except Exception as exc:
        await pending.settle(item.id, "failed")
        await usage.record_owner_send(item.chat_id, item.id, "failed", None)
        if isinstance(exc, usage.Denied):
            raise
        raise usage.Denied(503, "card_journal_unavailable") from None

    async def last_check() -> None:
        voided = await pending.final_check(item.id)
        if voided is not None:
            raise _Voided(voided)

    try:
        await telegram.check_account(client)
        message_id = await telegram.send_approved(client, item.chat_id, item.text or "",
                                                  item.reply_to, last_check)
    except usage.Denied as exc:
        status = exc.status_name if isinstance(exc, _Voided) else "failed"
        await pending.settle(item.id, status)
        await usage.record_owner_send(item.chat_id, item.id, status, None)
        await duet_check.journal(card, item, status)
        raise exc from None
    except Exception:
        await pending.settle(item.id, "unknown")
        await usage.record_owner_send(item.chat_id, item.id, "unknown", None)
        await duet_check.journal(card, item, "unknown")
        raise usage.Denied(502, "telegram_unavailable_check_history") from None
    await pending.settle(item.id, "sent", message_id)
    await usage.record_owner_send(item.chat_id, item.id, "sent", message_id)
    await duet_check.journal(card, item, "sent", message_id)
    return {"pending_id": item.id, "status": "sent", "message_id": message_id}


def router(client: TelegramClient) -> APIRouter:
    routes = APIRouter()
    pages = DialogPages(client)

    # Registered before /duet/{operation}, which would otherwise claim the path.
    @routes.post("/duet/execute", include_in_schema=False)
    async def execute(request: Request) -> dict[str, Any]:
        if not _approval_ok(request.headers.get("x-duet-approval")):
            raise HTTPException(401, "approval_secret_required")
        try:
            args = _Status.model_validate(await request.json())
        except ValueError:
            raise HTTPException(422, "invalid_arguments") from None
        try:
            return await execute_approved(client, args.pending_id)
        except usage.Denied as exc:
            log.info("telegram_duet execute: %s", exc.reason)
            raise HTTPException(exc.status, exc.reason) from None

    async def _checked(args: duet_check.CheckSend, who: str | usage.HubCaller,
                       audit_id: int) -> dict[str, Any]:
        """No timeout around it: an ok goes on to the send, like the owner's button."""
        if not isinstance(who, usage.HubCaller):
            raise usage.Denied(403, "insufficient_scope")
        try:
            result = await duet_check.check_send(
                args, who.agent, lambda pending_id: execute_approved(client, pending_id))
        except usage.Denied:
            await usage.finish(audit_id, "denied")
            raise
        await usage.finish(audit_id, "done")
        return result

    async def serve(operation: str, who: str | usage.HubCaller, request: Request) -> dict[str, Any]:
        try:
            initial = await usage.check_scope(who, operation)
            try:
                args = _MODELS[operation].model_validate(await request.json())
            except ValueError:
                raise usage.Denied(422, "invalid_arguments") from None
            if isinstance(args, _Prepare) and (args.request_id is None) == isinstance(who, usage.HubCaller):
                # Hub sends must carry a request_id; the OAuth connector never has one.
                raise usage.Denied(422, "invalid_arguments")
            if isinstance(args, _Prepare) and args.task_id and args.request_id is None:
                raise usage.Denied(422, "invalid_arguments")
            if isinstance(args, _Prepare) and (seen := await _replayed(args, initial.family_id)):
                return seen  # a retry costs no quota and never touches Telegram
            audit_id = await usage.reserve(who, operation, getattr(args, "chat_id", None))
            if isinstance(args, duet_check.CheckSend):
                return await _checked(args, who, audit_id)
            try:
                async with asyncio.timeout(25):
                    result = await _execute(client, args, pages, initial)
                    grant = await usage.check_scope(who, operation)
                    if grant != initial:
                        raise usage.Denied(403, "grant_changed")
            except usage.Denied:
                await usage.finish(audit_id, "denied")
                raise
            except Exception:
                # Telegram's exception or HTTP validation payload may contain the message.
                await usage.finish(audit_id, "failed")
                raise usage.Denied(502, "telegram_unavailable") from None
            if isinstance(args, _Prepare):
                result = await _queued(args, result, grant.family_id)
            await usage.finish(audit_id, "done", getattr(args, "message_id", None))
            return result
        except usage.Denied as exc:
            log.info("telegram_duet %s: %s", operation, exc.reason)
            raise HTTPException(exc.status, exc.reason) from None

    @routes.post("/duet/{operation}", include_in_schema=False)
    async def perform(operation: Operation, request: Request) -> dict[str, Any]:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(401, "invalid_grant")
        if operation in ("check", "file"):  # hub only
            raise HTTPException(403, "insufficient_scope")
        return await serve(operation, token, request)

    @routes.post("/hub/{operation}", include_in_schema=False)
    async def perform_for_hub(operation: Operation, request: Request) -> dict[str, Any]:
        """Internal path of the MCP hub: the mcp service vouches for the agent with INTERNAL_SECRET;
        rights are re-read from the hub's own tables on every call."""
        if not internal_secret_ok(request.headers.get("x-internal-secret"),
                                  os.environ.get("INTERNAL_SECRET")):
            raise HTTPException(401, "invalid_grant")
        agent = request.headers.get("x-vera-hub-agent", "")
        if agent not in duet.HUB_AGENTS or operation not in duet.HUB_OPERATIONS:
            raise HTTPException(403, "insufficient_scope")
        return await serve(operation, usage.HubCaller(agent), request)

    return routes
