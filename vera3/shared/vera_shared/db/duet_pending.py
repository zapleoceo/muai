"""Claude Duet sends waiting for the owner's decision in Vera's bot.

The agent only prepares. The owner's button press (bot-telegram, checked from.id) moves a
row from pending to approved exactly once, and only then can the userbot send it. Every
final state clears the text, so it lives in the database only until the decision or TTL.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, update

from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetPendingSend
from vera_shared.timeutil import utc_naive_now

TTL = timedelta(minutes=10)
FINAL = ("sent", "cancelled", "expired", "unknown", "rejected", "failed")


@dataclass(frozen=True)
class Pending:
    id: str
    client_id: str
    chat_id: int
    chat_title: str
    reply_to: int | None
    text: str | None
    payload_hash: str
    status: str
    expires_at: datetime
    notice_message_id: int | None
    message_id: int | None


def _snapshot(row: DuetPendingSend) -> Pending:
    return Pending(row.id, row.client_id, row.chat_id, row.chat_title, row.reply_to, row.text,
                   row.payload_hash, row.status, row.expires_at, row.notice_message_id,
                   row.message_id)


def payload_hash(chat_id: int, reply_to: int | None, text: str) -> str:
    return hashlib.sha256(f"{chat_id}\x00{reply_to or ''}\x00{text}".encode()).hexdigest()


def intact(item: Pending) -> bool:
    return item.text is not None and secrets.compare_digest(
        item.payload_hash, payload_hash(item.chat_id, item.reply_to, item.text))


async def create(client_id: str, chat_id: int, chat_title: str, reply_to: int | None,
                 text: str) -> Pending:
    now = utc_naive_now()
    row = DuetPendingSend(id=secrets.token_hex(16), client_id=client_id, chat_id=chat_id,
                          chat_title=chat_title[:256], reply_to=reply_to, text=text,
                          payload_hash=payload_hash(chat_id, reply_to, text), status="pending",
                          created_at=now, expires_at=now + TTL)
    async with get_session() as db:
        db.add(row)
        await db.flush()
        return _snapshot(row)


async def get(pending_id: str) -> Pending | None:
    async with get_session() as db:
        row = await db.get(DuetPendingSend, pending_id)
        return _snapshot(row) if row else None


async def expire_overdue() -> list[Pending]:
    """Past TTL: undecided or never-executed → expired, stuck mid-send → unknown; text cleared.

    Returns them so the bot can strike the buttons.
    """
    now = utc_naive_now()
    async with get_session() as db:
        rows = (await db.scalars(select(DuetPendingSend).where(
            DuetPendingSend.status.in_(("pending", "approved", "sending")),
            DuetPendingSend.expires_at <= now))).all()
        expired = []
        for row in rows:
            final = "unknown" if row.status == "sending" else "expired"
            done = await db.execute(update(DuetPendingSend).where(
                DuetPendingSend.id == row.id, DuetPendingSend.status == row.status).values(
                status=final, text=None, decided_at=row.decided_at or now))
            if done.rowcount == 1:
                expired.append(_snapshot(row))
        return expired


async def unannounced() -> list[Pending]:
    async with get_session() as db:
        rows = (await db.scalars(select(DuetPendingSend).where(
            DuetPendingSend.status == "pending", DuetPendingSend.notice_message_id.is_(None),
            DuetPendingSend.expires_at > utc_naive_now()).order_by(
            DuetPendingSend.created_at))).all()
        return [_snapshot(r) for r in rows]


async def announced(pending_id: str, notice_message_id: int) -> None:
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).where(DuetPendingSend.id == pending_id).values(
            notice_message_id=notice_message_id))


async def decide(pending_id: str, notice_message_id: int, approve: bool) -> bool:
    """One owner decision per preview message: True if this press changed the state."""
    values: dict[str, object] = {"status": "approved" if approve else "cancelled",
                                 "decided_at": utc_naive_now()}
    if not approve:
        values["text"] = None
    async with get_session() as db:
        done = await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == pending_id, DuetPendingSend.status == "pending",
            DuetPendingSend.notice_message_id == notice_message_id,
            DuetPendingSend.expires_at > utc_naive_now()).values(**values))
        return done.rowcount == 1


async def take_approved(pending_id: str) -> Pending | None:
    """approved → sending, once; the caller then settles it to a final state."""
    async with get_session() as db:
        row = await db.get(DuetPendingSend, pending_id)
        if row is None:
            return None
        done = await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == pending_id, DuetPendingSend.status == "approved").values(
            status="sending"))
        return _snapshot(row) if done.rowcount == 1 else None


async def settle(pending_id: str, status: str, message_id: int | None = None) -> None:
    if status not in FINAL:
        raise ValueError(f"not a final status: {status}")
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).where(DuetPendingSend.id == pending_id).values(
            status=status, text=None, message_id=message_id))
