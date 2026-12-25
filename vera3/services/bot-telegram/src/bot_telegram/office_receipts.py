"""Durable Telegram delivery receipts shared by Room and incoming messages."""
from __future__ import annotations

import hashlib
import re
from datetime import timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.clarification import KIND as INBOX
from vera_shared.inbox.clarification import (
    UNASKED,
    decision_context,
    telegram_allowed,
)
from vera_shared.inbox.source_link import source_link, visible_source
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_engine import DELIVERY
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.delivery_claim import classify_send_error

KIND = DELIVERY
REPLY = "office_tg_reply"
HEADER = "Вопрос Офиса №"
INCOMING = "Уточнение по входящему №"
Delivery = tuple[str, str, str, str | None]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def reserve(item: Item, message: str, *, html: str | None = None, visible: str | None = None) -> Delivery:
    field = "delivery" if item.kind == INBOX else "state"
    item.body = {**item.body, field: "sending", "digest": _digest(message),
                 "attempts": item.body.get("attempts", 0) + 1}
    item.body.pop("retry_at", None)
    if visible:
        item.body["visible_digest"] = _digest(visible)
    return item.kind, item.id, message, html


async def claim_incoming(db: AsyncSession, now: str) -> Delivery | None:
    body = Item.body
    query = (select(Item).where(
        Item.kind == INBOX, body["room"].as_string() == office_room(),
        body["status"].as_string() == "open",
        body["owner_decision"].as_boolean().is_(True),
        or_(body["delivery"].as_string() == "pending",
            (body["delivery"].as_string() == "rejected") & (body["retry_at"].as_string() <= now)),
    ).order_by(body["at"].as_string()).limit(1).with_for_update(skip_locked=True))
    item = await db.scalar(query)
    if not item:
        return None
    ident = item.body.get("event_id")
    event = (await db.get(EventRow, ident) if type(ident) is int and 0 < ident < 2**63
             and str(ident) == item.id else None)
    prompt = item.body["question"]
    summary = decision_context(item.body.get("owner_context"), prompt)
    if (not summary or not event or not visible_source(event) or not await telegram_allowed(
            db, event, prompt, item.body.get("project"), utc_naive_now(),
            required=item.body.get("required") is True)):
        # Nobody would see it otherwise: the question stays open and Telegram never tries it again.
        item.body = {**{key: value for key, value in item.body.items() if key != "retry_at"},
                     "delivery": "manual", UNASKED: True}
        return None
    channel = {"gmail": "Gmail", "telegram": "Telegram", "whatsapp": "WhatsApp", "zalo": "Zalo"}[event.source]
    link = source_link(event)
    origin = f"Сообщение в Пульте — https://my.zapleo.com/#event:{ident}"
    if link:
        origin = f"Письмо в Gmail — {link}" if channel == "Gmail" else f"Сообщение в Telegram — {link}"
    return reserve(item, f"{channel}\n{summary}\n{prompt}\n\n{origin}\n"
                   f"Вопрос в Пульте — https://my.zapleo.com/#inbox:{ident}\n"
                   "Ответьте на это сообщение.")


def _link(db: AsyncSession, item: Item, key: str, mid: int) -> None:
    incoming = item.kind == INBOX
    ref = {"event_id": int(item.id)} if incoming else {"qid": int(item.id), "task_id": item.body["task_id"]}
    field = "delivery" if incoming else "state"
    item.body = {**item.body, field: "sent", "message_id": mid}
    db.add(Item(kind=REPLY, id=key, body={**ref, "room": item.body["room"]}))


async def settle(kind: str, ident: str, owner: int, bot: int, mid: int | None, error: Exception | None) -> None:
    field = "delivery" if kind == INBOX else "state"
    async with get_session() as db:
        claim = await db.get(Item, (kind, ident), with_for_update=True)
        if not claim or claim.body[field] != "sending":
            return
        if type(mid) is int and mid > 0:
            _link(db, claim, f"{owner}:{bot}:{mid}", mid)
        elif error is not None and classify_send_error(error) == "error":
            delay = max(getattr(error, "retry_after", 0), 30 * 2 ** min(5, claim.body["attempts"] - 1))
            retry = utc_naive_now() + timedelta(seconds=delay)
            claim.body = {**claim.body, field: "rejected", "retry_at": retry.isoformat()}
        else:
            claim.body = {**claim.body, field: "unknown"}


async def recover(key: str, original: str) -> None:
    """A direct reply to the exact message sent by our bot proves ambiguous delivery."""
    match = re.match(rf"({HEADER}|{INCOMING})([1-9][0-9]{{0,18}}) · ", original)
    if not match and original.partition("\n")[0] in {"Gmail", "Telegram", "WhatsApp"}:
        match = re.search(r"\n(Вопрос в Пульте — )https://my\.zapleo\.com/#inbox:([1-9]\d{0,18})"
                          r"\nОтветьте на это сообщение\.\Z", original)
    if not match:
        return
    kind, field = (KIND, "state") if match[1] == HEADER else (INBOX, "delivery")
    async with get_session() as db:
        claim = await db.get(Item, (kind, match[2]), with_for_update=True)
        if (not claim or claim.body.get(field) not in {"sending", "unknown"}
                or claim.body.get("room") != office_room() or _digest(original) not in (claim.body.get("digest"), claim.body.get("visible_digest"))):
            return
        if not await db.get(Item, (REPLY, key)):
            _link(db, claim, key, int(key.rsplit(":", 1)[1]))
