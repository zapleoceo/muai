"""Private userbot adapter. Each action independently validates the original OAuth bearer."""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from telethon import TelegramClient
from vera_shared import telegram_duet as duet
from vera_shared.auth import internal_secret_ok
from vera_shared.db import duet_media
from vera_shared.db import duet_pending as pending
from vera_shared.db import duet_usage as usage

from ingestor_telegram import (
    duet_approved,
    duet_check,
    duet_own,
    duet_read,
    duet_send_state,
    duet_standing,
)
from ingestor_telegram.duet_pages import DialogPages
from ingestor_telegram.duet_requests import MODELS, Operation, Prepare, Status

log = logging.getLogger(__name__)


def _approval_ok(header: str | None) -> bool:
    secret = os.environ.get("DUET_APPROVAL_SECRET", "")
    return bool(secret) and hmac.compare_digest(header or "", secret)


def router(client: TelegramClient) -> APIRouter:
    routes = APIRouter()
    pages = DialogPages(client)

    # Registered before /duet/{operation}, which would otherwise claim the path.
    @routes.post("/duet/execute", include_in_schema=False)
    async def execute(request: Request) -> dict[str, Any]:
        if not _approval_ok(request.headers.get("x-duet-approval")):
            raise HTTPException(401, "approval_secret_required")
        try:
            args = Status.model_validate(await request.json())
        except ValueError:
            raise HTTPException(422, "invalid_arguments") from None
        try:
            return await duet_approved.execute_approved(client, args.pending_id)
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
                args, who.agent, lambda pending_id: duet_approved.execute_approved(client, pending_id))
        except usage.Denied:
            await usage.finish(audit_id, "denied")
            raise
        await usage.finish(audit_id, "done")
        return result

    async def _delivered(who: str | usage.HubCaller, result: dict[str, Any]) -> dict[str, Any]:
        if isinstance(who, usage.HubCaller) and who.agent == duet.EDITOR:
            return await duet_standing.deliver(
                result, lambda pending_id: duet_approved.execute_approved(client, pending_id))
        item = await pending.get(result["pending_id"])
        if item is not None and item.status == "approved":
            return {**result, **await duet_approved.execute_approved(client, item.id)}
        return result

    async def serve(operation: str, who: str | usage.HubCaller, request: Request) -> dict[str, Any]:
        try:
            initial = await usage.check_scope(who, operation)
            post = isinstance(who, usage.HubCaller) and who.agent == duet.EDITOR
            try:
                args = MODELS[operation].model_validate(await request.json())
            except ValueError:
                raise usage.Denied(422, "invalid_arguments") from None
            if isinstance(args, Prepare):
                try:
                    args = args.edited(owner=duet_own.is_owner(args.chat_id), post=post)
                except ValueError:
                    raise usage.Denied(422, "check_https_links_and_telegram_length") from None
            if post:
                await duet_standing.check_arguments(args)
            if isinstance(args, Prepare) and (args.request_id is None) == isinstance(who, usage.HubCaller):
                # Hub sends must carry a request_id; the OAuth connector never has one.
                raise usage.Denied(422, "invalid_arguments")
            if isinstance(args, Prepare) and args.task_id and args.request_id is None:
                raise usage.Denied(422, "invalid_arguments")
            if isinstance(args, Prepare) and (seen := await duet_send_state.replayed(args, initial.family_id)):
                return await _delivered(who, seen)  # a retry costs no quota and never touches Telegram
            audit_id = await usage.reserve(who, operation, getattr(args, "chat_id", None),
                                           review_part=isinstance(args, duet_check.CheckSend) and args.part is not None)
            if isinstance(args, duet_check.CheckSend):
                return await _checked(args, who, audit_id)
            try:
                async with asyncio.timeout(25):
                    if isinstance(args, duet_media.Upload):
                        result = await duet_media.put(args, initial.family_id)
                    else:
                        result = await duet_read.answer(client, args, pages, initial)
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
            if isinstance(args, Prepare):
                try:
                    result = await duet_send_state.queued(args, result, grant.family_id)
                except usage.Denied:
                    await usage.finish(audit_id, "denied")
                    raise
            await usage.finish(audit_id, "done", getattr(args, "message_id", None))
            return await _delivered(who, result) if isinstance(args, Prepare) else result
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
    async def perform_for_hub(operation: Operation | Literal["upload_part", "scheduled"], request: Request) -> dict[str, Any]:
        """Internal path of the MCP hub: the mcp service vouches for the agent with INTERNAL_SECRET;
        rights are re-read from the hub's own tables on every call."""
        if not internal_secret_ok(request.headers.get("x-internal-secret"),
                                  os.environ.get("INTERNAL_SECRET")):
            raise HTTPException(401, "invalid_grant")
        agent = request.headers.get("x-vera-hub-agent", "")
        if operation not in duet.hub_operations(agent):
            raise HTTPException(403, "insufficient_scope")
        return await serve(operation, usage.HubCaller(agent), request)

    return routes
