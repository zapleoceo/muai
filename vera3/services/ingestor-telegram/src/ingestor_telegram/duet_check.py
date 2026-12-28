"""The other coordinator checks a prepared message instead of the owner.

Only for a message tied to an Office card the owner set himself. The check is bound to the
payload hash, recorded in the card and spent by one send. The author never checks himself.
"""
from __future__ import annotations

import hmac
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_media
from vera_shared.db import duet_pending as pending
from vera_shared.db.duet_usage import Denied
from vera_shared.hub.telegram import family_agent
from vera_shared.office import (
    outbound,
    outbound_journal,
    outbound_message,
    outbound_owner,
)
from vera_shared.office.intake_common import office_room
from vera_shared.office.send_topics import owner_topic
from vera_shared.room.task_errors import TaskNotFound
from vera_shared.timeutil import utc_naive_now

# A command or a mention reaches a bot even inside a group.
_BOT_CALL = re.compile(r"(?:^|\s)/[A-Za-z]|@\w*bot\b", re.IGNORECASE)
log = logging.getLogger(__name__)


class CheckSend(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pending_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    part: Annotated[int, Field(strict=True, ge=0, lt=duet_media.PARTS)] | None = None
    verdict: Literal["ok", "reject"] | None = None
    hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    note: Annotated[str, Field(max_length=outbound_message.MAX_NOTE)] | None = None


def _digest(chat_id: int, text: str, attachment_id: str | None = None) -> str:
    """The same text to the same chat, whatever message it replies to."""
    return pending.payload_hash(chat_id, None, text, attachment_id)


async def tie_to_card(task_id: str, key: str, chat_id: int, text: str, title: str, agent: str,
                      to_bot: bool, *, attachment_id: str | None = None, filename: str = "") -> bool:
    """Record the message in the card. True: a check is enough; False: the owner decides."""
    unclear = await pending.uncertain(key, chat_id, text, attachment_id)
    try:
        return await outbound.prepare(
            office_room(), task_id, outbound_message.Message(
                key, _digest(chat_id, text, attachment_id), "telegram", title,
                owner_only=to_bot or unclear or bool(_BOT_CALL.search(text)) or owner_topic(text) or bool(filename and owner_topic(filename))),
            outbound_message.coordinator(agent))
    except TaskNotFound:
        raise Denied(404, "task_not_found") from None
    except outbound_message.SendRefused as exc:
        raise Denied(409, str(exc)) from None


async def check_send(args: CheckSend, agent: str,
                     execute: Callable[[str], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
    """Without a verdict: show the message. With one: record it and, if ok, send once."""
    item = await pending.get(args.pending_id)
    author = family_agent(item.grant_family) if item else None
    card = await outbound_journal.find(args.pending_id) if author else None
    if item is None or card is None or item.client_id != duet.pinned_client():
        raise Denied(404, "pending_not_found")
    if author == agent:
        raise Denied(403, "author_cannot_check")
    if (item.status != pending.CHECKING or item.expires_at <= utc_naive_now()
            or not pending.intact(item)):
        raise Denied(409, "not_waiting_for_check")
    digest = _digest(item.chat_id, item.text or "", item.attachment_id)
    unclear = await pending.uncertain(item.id, item.chat_id, item.text or "", item.attachment_id)
    if args.part is not None:
        if args.verdict or not item.attachment_id or not hmac.compare_digest(args.hash or "", item.payload_hash):
            raise Denied(409, "hash_mismatch")
        return await duet_media.inspect(item.grant_family, item.chat_id, item.attachment_id, item.id, part=args.part)
    if args.verdict is None:
        extra = {}
        if item.attachment_id:
            extra["attachment"] = await duet_media.inspect(item.grant_family, item.chat_id, item.attachment_id, item.id)
        return {**extra, "pending_id": item.id, "status": item.status, "hash": item.payload_hash,
                "author": author, "task_id": card.task_id, "chat_id": item.chat_id,
                "chat_title": item.chat_title, "reply_to": item.reply_to, "text": item.text,
                "owner_request": await outbound_owner.words_of(card.room, card.task_id),
                "earlier_unknown": unclear, "earlier_uncertain": await outbound_journal.earlier_uncertain(
                    card.room, card.task_id, item.id, digest),
                "already_sent": await pending.already_sent(item.id, item.chat_id, item.text or "", item.attachment_id)}
    if not hmac.compare_digest(args.hash or "", item.payload_hash):
        raise Denied(409, "hash_mismatch")
    if unclear and args.verdict == "ok":
        raise Denied(409, "earlier_attempt_unknown_owner_decides")
    try:
        await outbound.check(card.room, card.task_id, item.id, digest,
                             outbound_message.coordinator(agent), ok=args.verdict == "ok", note=args.note)
    except outbound_message.SendRefused as exc:
        raise Denied(409, str(exc)) from None
    if args.verdict == "reject":
        await pending.settle(item.id, "rejected")
        return {"pending_id": item.id, "status": "rejected", "message_id": None}
    if not await pending.approve_checked(item.id):
        await journal(card, item, outbound_message.FAILED)
        raise Denied(409, "expired_or_revoked")
    return await execute(item.id)


async def begin(item: pending.Pending) -> outbound_message.Card | None:
    """The card of an approved send, with the check spent; None when it has no card.

    Only a send the owner decided on in the bot has a notice, so nothing else skips the check.
    """
    card, agent = await outbound_journal.find(item.id), family_agent(item.grant_family)
    if card is None or agent is None:
        return None
    by_owner = item.notice_message_id is not None
    if not by_owner and await pending.uncertain(item.id, item.chat_id, item.text or "", item.attachment_id):
        raise Denied(409, "earlier_attempt_unknown_owner_decides")
    try:
        await outbound.start(card.room, card.task_id, item.id, outbound_message.coordinator(agent),
                             owner_approved=by_owner)
    except (outbound_message.SendRefused, TaskNotFound) as exc:
        log.info("telegram_duet %s: card refused the send: %s", item.id, type(exc).__name__)
        raise Denied(409, "check_required") from None
    return card


async def journal(card: outbound_message.Card | None, item: pending.Pending, status: str,
                  message_id: int | None = None) -> None:
    """The outcome in the card. A failed write never turns into a second send."""
    if card is None:
        return
    outcome = status if status in outbound_message.OUTCOMES else outbound_message.FAILED
    try:
        await outbound.finish(card.room, card.task_id, item.id,
                              outbound_message.coordinator(family_agent(item.grant_family) or ""), outcome,
                              outbound_message.telegram_link(item.chat_id, message_id))
    except Exception:
        log.exception("telegram_duet %s: card journal failed after %s", item.id, outcome)
