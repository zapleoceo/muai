"""Prepared sends: the pending row a prepare creates, its replay and the status the agent sees."""
from __future__ import annotations

from typing import Any

from vera_shared import telegram_duet as duet
from vera_shared.db import duet_direct as direct
from vera_shared.db import duet_media
from vera_shared.db import duet_own as own
from vera_shared.db import duet_pending as pending
from vera_shared.db import duet_usage as usage
from vera_shared.db.duet_grants import DuetGrant
from vera_shared.hub.telegram import family_agent

from ingestor_telegram import duet_check, duet_own, duet_standing
from ingestor_telegram.duet_requests import Prepare

_NEXT = "The owner approves or cancels in Vera's Telegram bot; poll telegram_send_status."
_NEXT_CHECK = ("Ask the other coordinator (DOT or Claude Duet) in the card to call telegram_send_check "
               "with this pending_id. The server sends once after his ok; poll telegram_send_status.")


def _view(item: pending.Pending) -> dict[str, Any]:
    if item.status.startswith("direct_"):
        return {"pending_id": item.id, "status": direct.send_view(item.status),
                "message_id": item.message_id, "owner_notice": direct.owner_notice(item.status)}
    return {"pending_id": item.id, "status": own.public_status(item.status),
            "expires_at": item.expires_at.isoformat() + "Z", "message_id": item.message_id}


async def status(pending_id: str, grant: DuetGrant) -> dict[str, Any]:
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
    if duet_standing.is_standing(item):
        return duet_standing.NEXT
    return _NEXT_CHECK if item.status == pending.CHECKING else _NEXT


async def queued(args: Prepare, preview: dict[str, Any], family: str) -> dict[str, Any]:
    to_bot = preview.pop("to_bot")
    status = "pending"
    if args.attachment_id:
        if duet_own.is_owner(args.chat_id) and args.reply_to:
            raise usage.Denied(422, "invalid_arguments")
        preview["attachment"] = await duet_media.inspect(family, args.chat_id, args.attachment_id)
    try:
        if duet_own.is_owner(args.chat_id):
            status = own.QUEUED
            if args.task_id:
                await duet_own.require_card(args.task_id)
                await duet_own.journal(args.task_id, pending.prepare_key(family, args.request_id),
                                       args.chat_id, args.text, family_agent(family) or duet.ACTOR,
                                       attachment_id=args.attachment_id)
        elif args.task_id and await duet_check.tie_to_card(
                args.task_id, pending.prepare_key(family, args.request_id),
                args.chat_id, args.text, preview["chat_title"], family_agent(family), to_bot,
                attachment_id=args.attachment_id, filename=preview.get("attachment", {}).get("filename", "")):
            status = pending.CHECKING
        elif duet_standing.permits(args, family):
            status = "approved"
        item = await pending.create(duet.pinned_client(), family, args.chat_id,
                                    preview["chat_title"], args.reply_to, args.text,
                                    args.request_id, status=status, attachment_id=args.attachment_id)
    except pending.SecretMissing:
        raise usage.Denied(503, "owner_approval_unconfigured") from None
    except pending.RequestIdReused:
        raise usage.Denied(409, "request_id_reused") from None
    return {**_view(item), "preview": {**preview, "reply_to": args.reply_to, "text": args.text},
            "next": _next(item)}


async def replayed(args: Prepare, family: str) -> dict[str, Any] | None:
    """The first answer to this request_id, found before any quota is spent."""
    if args.request_id is None:
        return None
    try:
        item = await pending.get(pending.prepare_key(family, args.request_id))
        if item is None:
            return None
        pending.same_request(item, args.chat_id, args.reply_to, args.text, args.attachment_id)
    except pending.SecretMissing:
        raise usage.Denied(503, "owner_approval_unconfigured") from None
    except pending.RequestIdReused:
        raise usage.Denied(409, "request_id_reused") from None
    preview = {"chat_id": item.chat_id, "chat_title": item.chat_title, "reply_to": item.reply_to,
               "text": args.text}
    if item.attachment_id and item.status not in pending.FINAL:
        preview["attachment"] = await duet_media.inspect(family, item.chat_id, item.attachment_id, item.id)
    return {**_view(item), "preview": preview, "next": _next(item)}
