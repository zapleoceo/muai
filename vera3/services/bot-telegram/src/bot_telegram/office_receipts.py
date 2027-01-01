"""Durable Telegram delivery receipts shared by Room and incoming messages."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.tx_retry import run_transaction
from vera_shared.inbox.clarification import (
    FAST_OWNER_ROUTE,
    UNASKED,
    VERIFIED_OWNER_PROJECT,
    decision_context,
    telegram_allowed,
)
from vera_shared.inbox.clarification import KIND as INBOX
from vera_shared.inbox.runtime_rapid import owner_fallback, owner_reply_review
from vera_shared.inbox.source_link import source_link, visible_source
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_engine import DELIVERY
from vera_shared.telegram_send import classify_send_error
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.chat_echo import bot_messages
from vera_shared.voice_help.send_policy import (
    CLAIM_TIMEOUT,
    MAX_RESULT_AGE,
    REPEAT_AFTER,
    REPEAT_NOTE,
    due,
    stamp,
)

from bot_telegram.office_links import incoming_message

KIND = DELIVERY
REPLY = "office_tg_reply"
HEADER = "Вопрос Офиса №"
INCOMING = "Уточнение по входящему №"
REMINDED = "reminded_at"
#: The single repeat after an unknown outcome: when it is due, whether it was made, digests of the first message.
REPEAT_AT, REPEATED, EARLIER = "repeat_at", "repeated", "earlier"
Delivery = tuple[str, str, str, str | None]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _field(kind: str) -> str:
    return "delivery" if kind == INBOX else "state"


def due_again(field: str, now: str) -> Any:
    """Refused by Telegram, or unknown with a repeat due: receipts that may be sent once more."""
    state = Item.body[field].as_string()
    return or_((state == "rejected") & (Item.body["retry_at"].as_string() <= now),
               (state == "unknown") & (Item.body[REPEAT_AT].as_string() <= now))


def carried(item: Item) -> dict[str, Any]:
    """What a new attempt keeps from the previous one. After an unknown outcome it becomes the repeat."""
    body = item.body
    kept = {key: body[key] for key in (REMINDED, REPEATED, EARLIER) if key in body}
    if body.get(_field(item.kind)) == "unknown":
        kept |= {REPEATED: True, EARLIER: [body[k] for k in ("digest", "visible_digest") if body.get(k)]}
    return kept


def reserve(item: Item, message: str, *, html: str | None = None, visible: str | None = None) -> Delivery:
    item.body = {**item.body, _field(item.kind): "sending", "digest": _digest(message),
                 "attempts": item.body.get("attempts", 0) + 1, "claimed_at": utc_naive_now().isoformat()}
    for key in ("retry_at", REPEAT_AT):
        item.body.pop(key, None)
    if visible:
        item.body["visible_digest"] = _digest(visible)
    return item.kind, item.id, message, html


async def claim_incoming(db: AsyncSession, now: str) -> Delivery | None:
    await owner_reply_review.review_delivered(db, now)
    body = Item.body
    query = (select(Item).where(
        Item.kind == INBOX, body["room"].as_string() == office_room(),
        body["status"].as_string() == "open",
        body["owner_decision"].as_boolean().is_(True),
        or_(body["delivery"].as_string() == "pending", due_again("delivery", now)),
    ).order_by(body["at"].as_string()).limit(1).with_for_update(skip_locked=True))
    item = await db.scalar(query)
    if not item:
        return None
    ident = item.body.get("event_id")
    event = (await db.get(EventRow, ident) if type(ident) is int and 0 < ident < 2**63
             and str(ident) == item.id else None)
    prompt = item.body["question"]
    summary = decision_context(item.body.get("owner_context"), prompt)
    project = item.body.get("project")
    if (not summary or not event or not visible_source(event)
            or (item.body.get(FAST_OWNER_ROUTE) and not await owner_fallback.source_current(
                db, event, project, verified=item.body.get(VERIFIED_OWNER_PROJECT) is True,
            ))
            or not await telegram_allowed(db, event, prompt, project, utc_naive_now())):
        if item.body.get(FAST_OWNER_ROUTE) and item.body.get("delivery") == "unknown":
            # An earlier attempt could have arrived. Keep its receipt state for reconciliation.
            item.body = {key: value for key, value in item.body.items() if key != REPEAT_AT}
        elif not await owner_fallback.hand_over(db, item):
            item.body = {**{key: value for key, value in item.body.items() if key not in ("retry_at", REPEAT_AT)},
                         "delivery": "manual", UNASKED: True}
        return None
    if await owner_reply_review.hand_over(db, item, event):
        return None
    item.body = {**item.body, **carried(item)}
    note = REPEAT_NOTE if item.body.get(REPEATED) else ""
    channel = {"gmail": "Gmail", "telegram": "Telegram", "whatsapp": "WhatsApp", "zalo": "Zalo"}[event.source]
    html, plain, visible = incoming_message(channel, f"{note}{summary}\n{prompt}", ident, source_link(event))
    return reserve(item, plain, html=html, visible=visible)


async def _link(db: AsyncSession, item: Item, key: str, mid: int | None) -> None:
    incoming = item.kind == INBOX
    ref = {"event_id": int(item.id)} if incoming else {"qid": int(item.id), "task_id": item.body["task_id"]}
    sent = item.body.get(_field(item.kind)) == "sent"
    if not sent or mid is not None and "message_id" not in item.body:
        receipt = {"message_id": mid} if mid is not None else {}
        item.body = {**item.body, _field(item.kind): "sent", **receipt}
        item.body.pop(REPEAT_AT, None)
    if not await db.get(Item, (REPLY, key)):
        db.add(Item(kind=REPLY, id=key, body={**ref, "room": item.body["room"]}))


async def settle(kind: str, ident: str, owner: int, bot: int, mid: int | None, error: Exception | None) -> None:
    field = _field(kind)

    async def write(db: AsyncSession) -> None:
        claim = await db.get(Item, (kind, ident), with_for_update=True)
        received = type(mid) is int and mid > 0
        # A receipt that came after the claim was given up is still a receipt.
        if not claim or claim.body[field] != "sending" and not received:
            return
        if received:
            await _link(db, claim, f"{owner}:{bot}:{mid}", mid)
        elif error is not None and classify_send_error(error) == "error":
            if kind == INBOX and await owner_fallback.hand_over(db, claim):
                return
            delay = max(getattr(error, "retry_after", 0), 30 * 2 ** min(5, claim.body["attempts"] - 1))
            retry = utc_naive_now() + timedelta(seconds=delay)
            claim.body = {**claim.body, field: "rejected", "retry_at": retry.isoformat()}
        else:
            _unknown(claim, utc_naive_now() + REPEAT_AFTER)


    # Inbox answers and dispatch hold these rows in a different order. No send is retried here.
    await run_transaction(write)

def _unknown(claim: Item, repeat_at: datetime | None) -> None:
    """A reminder is never repeated: the question itself is already in the chat."""
    again = repeat_at is not None and not claim.body.get(REPEATED) and not claim.body.get(REMINDED)
    claim.body = {**claim.body, _field(claim.kind): "unknown", **({REPEAT_AT: repeat_at.isoformat()} if again else {})}


async def settle_unclear(now: datetime) -> None:
    """Claims left by a stopped bot become unknown; before a repeat the chat itself is checked.

    A claim beyond the result retention window gets no repeat: nothing is sent long after the fact."""
    body = Item.body
    cutoff = now - MAX_RESULT_AGE
    unconfirmed = (
        (Item.kind == KIND)
        & (body["room"].as_string() == office_room())
        & body["state"].as_string().in_(("sent", "unknown"))
        & (body["claimed_at"].as_string() >= cutoff.isoformat())
        & body["chat_message_id"].as_integer().is_(None)
    )
    async with get_session() as db:
        rows = (await db.scalars(select(Item).where(Item.kind.in_((KIND, INBOX)), or_(
            body["state"].as_string() == "sending", body["delivery"].as_string() == "sending",
            body[REPEAT_AT].as_string() <= now.isoformat(), unconfirmed)).with_for_update(skip_locked=True))).all()
        observed = None
        for claim in rows:
            claimed = stamp(claim.body.get("claimed_at") or claim.body.get("at"))
            fresh = claimed is not None and now - claimed <= MAX_RESULT_AGE
            if claim.body.get(_field(claim.kind)) == "sending":
                if claimed is not None and now - claimed < CLAIM_TIMEOUT:
                    continue
                _unknown(claim, now if fresh else None)
            if claim.kind == KIND and fresh and claim.body.get("room") == office_room():
                if observed is None:
                    observed = {_digest(text): mid for text, mid in await bot_messages(cutoff)}
                for digest in (claim.body.get("visible_digest"), claim.body.get("digest"),
                               *claim.body.get(EARLIER, [])):
                    if digest in observed:
                        claim.body = {**claim.body, "state": "sent", "chat_message_id": observed[digest]}
                        claim.body.pop(REPEAT_AT, None)
                        break
            if not due(claim.body.get(REPEAT_AT), now):
                continue
            digests = {claim.body.get("digest"), claim.body.get("visible_digest")}
            if not fresh:
                claim.body = {k: v for k, v in claim.body.items() if k != REPEAT_AT}
            elif claim.kind != KIND and any(_digest(text) in digests for text, _ in await bot_messages(claimed)):
                # The bot's own message ID stays unknown: a direct reply restores it in `recover`.
                claim.body = {**{k: v for k, v in claim.body.items() if k != REPEAT_AT}, _field(claim.kind): "sent"}


async def recover(key: str, original: str) -> None:
    """A direct reply to the exact message sent by our bot proves ambiguous delivery."""
    match = re.match(rf"({HEADER}|{INCOMING})([1-9][0-9]{{0,18}}) · ", original)
    if not match and original.partition("\n")[0] in {"Gmail", "Telegram", "WhatsApp", "Zalo"}:
        match = re.search(r"\n(Вопрос в Пульте (?:— https://my\.zapleo\.com/#inbox:|№))([1-9]\d{0,18})"
                          r"\nОтветьте на это сообщение\.\Z", original)
    if not match:
        return
    kind, field = (KIND, "state") if match[1] == HEADER else (INBOX, "delivery")
    recoverable = {"sending", "unknown", "sent"} | ({"manual"} if kind == INBOX else set())
    async with get_session() as db:
        claim = await db.get(Item, (kind, match[2]), with_for_update=True)
        if (not claim or claim.body.get(field) not in recoverable
                or claim.body.get("room") != office_room() or _digest(original) not in (
                    claim.body.get("digest"), claim.body.get("visible_digest"), *claim.body.get(EARLIER, []))):
            return
        if not await db.get(Item, (REPLY, key)):
            mid = int(key.rsplit(":", 1)[1]) if kind == INBOX else None
            await _link(db, claim, key, mid)
