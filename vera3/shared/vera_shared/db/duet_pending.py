"""Claude Duet sends waiting for the owner's decision in Vera's bot.

The agent only prepares. The owner's button press (bot-telegram, checked from.id) moves a
row from pending to approved exactly once, and only then can the userbot send it. Each row
lives with the OAuth grant family that prepared it: revoking the grant kills the send.

The text is Fernet-encrypted with a key derived from DUET_APPROVAL_SECRET, which only
bot-telegram and ingestor-telegram hold, so the shared `vera` role, `vera_ro` and dumps
see ciphertext. Every final state and the TTL sweep clear it.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cryptography.fernet import InvalidToken
from sqlalchemy import ColumnElement, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import crypto
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_media
from vera_shared.db.duet_grants import family_may_send
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetPendingSend
from vera_shared.hub.telegram import family_agent
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.send_policy import CLAIM_TIMEOUT, MAX_RESULT_AGE

TTL = timedelta(minutes=10)
# A coordinator checks on his next round, not on a phone: the wait is longer than the owner's.
CHECK_TTL = timedelta(hours=24)
CHECKING = "checking"
# `notice_message_id` before the preview has a receipt: minus the claim time in seconds, then this after the repeat.
SHOWN_AGAIN = -1
REPEAT_AFTER = timedelta(seconds=60)
# Messages to the owner himself, see duet_own.
OWN_QUEUED, OWN_SENDING = "own_queued", "own_sending"
# Hub and button sends, then the statuses of direct sends (duet_direct).
UNCERTAIN = ("sending", "unknown", "direct_claimed", "direct_unknown")
SENT = ("sent", "direct_notice", "direct_showing", "direct_shown", "direct_nt_unk")
FINAL = ("sent", "cancelled", "expired", "unknown", "rejected", "failed", "revoked")


class SecretMissing(RuntimeError):
    pass


@dataclass(frozen=True)
class Pending:
    id: str
    client_id: str
    grant_family: str
    chat_id: int
    chat_title: str
    reply_to: int | None
    text: str | None
    payload_hash: str
    status: str
    expires_at: datetime
    notice_message_id: int | None
    message_id: int | None
    created_at: datetime | None = None
    decided_at: datetime | None = None
    attachment_id: str | None = None
    original_message_id: int | None = None


def _key() -> str:
    secret = os.environ.get("DUET_APPROVAL_SECRET", "")
    if not secret:
        raise SecretMissing("DUET_APPROVAL_SECRET is not set")
    return "telegram-duet-text:" + secret


def _open(stored: str | None) -> str | None:
    if stored is None:
        return None
    try:
        return crypto.decrypt(stored, secret=_key())
    except (InvalidToken, ValueError, SecretMissing):
        return None


def _snapshot(row: DuetPendingSend) -> Pending:
    return Pending(row.id, row.client_id, row.grant_family, row.chat_id, row.chat_title,
                   row.reply_to, _open(row.text), row.payload_hash, row.status, row.expires_at,
                   row.notice_message_id, row.message_id, row.created_at, row.decided_at, _open(row.attachment_id),
                   row.original_message_id)


def payload_hash(chat_id: int, reply_to: int | None, text: str, attachment_id: str | None = None) -> str:
    message = f"{chat_id}\x00{reply_to or ''}\x00{text}".encode()
    if attachment_id:
        message = b"attachment\x00" + attachment_id.encode() + b"\x00" + message
    return hmac.new(_key().encode(), message, hashlib.sha256).hexdigest()


def intact(item: Pending) -> bool:
    return item.text is not None and hmac.compare_digest(
        item.payload_hash, payload_hash(item.chat_id, item.reply_to, item.text, item.attachment_id))


class RequestIdReused(RuntimeError):
    """The same request_id came back with a different recipient or text."""


def prepare_key(grant_family: str, request_id: str) -> str:
    if family_agent(grant_family) == duet.EDITOR:
        # Rights given again must not open a second post of the same edition.
        grant_family = duet.HUB_FAMILY + duet.EDITOR
    return hashlib.sha256(f"prepare\x00{grant_family}\x00{request_id}".encode()).hexdigest()[:32]


async def create(client_id: str, grant_family: str, chat_id: int, chat_title: str,
                 reply_to: int | None, text: str, request_id: str | None = None, *,
                 status: str = "pending", attachment_id: str | None = None) -> Pending:
    """New row for the owner's button, for another coordinator (CHECKING), for the bot (OWN_QUEUED),
    or already approved by a standing decision of the owner ("approved").

    With a request_id a retry finds the first row instead of adding one.
    """
    now = utc_naive_now()
    key = prepare_key(grant_family, request_id) if request_id else secrets.token_hex(16)
    if request_id and (seen := await get(key)) is not None:
        return same_request(seen, chat_id, reply_to, text, attachment_id)
    row = DuetPendingSend(id=key, client_id=client_id, grant_family=grant_family,
                          chat_id=chat_id, chat_title=chat_title[:256], reply_to=reply_to,
                          text=crypto.encrypt(text, secret=_key()),
                          attachment_id=crypto.encrypt(attachment_id, secret=_key()) if attachment_id else None,
                          payload_hash=payload_hash(chat_id, reply_to, text, attachment_id),
                          status=status, created_at=now, decided_at=now if status == "approved" else None,
                          expires_at=now + (TTL if status in ("pending", "approved") else CHECK_TTL))
    try:
        async with get_session() as db:
            db.add(row)
            await db.flush()
            if attachment_id:
                await duet_media.bind(db, grant_family, chat_id, attachment_id, key, row.expires_at)
            return _snapshot(row)
    except IntegrityError:
        if not request_id or (seen := await get(key)) is None:
            raise
        return same_request(seen, chat_id, reply_to, text, attachment_id)


def same_request(seen: Pending, chat_id: int, reply_to: int | None, text: str,
                 attachment_id: str | None = None) -> Pending:
    if (seen.chat_id != chat_id or seen.reply_to != reply_to or seen.attachment_id != attachment_id
            or not _same_text(seen, text)):
        raise RequestIdReused("request_id was used for another message")
    return seen


def _same_text(seen: Pending, text: str) -> bool:
    return hmac.compare_digest(seen.payload_hash, payload_hash(seen.chat_id, seen.reply_to, text, seen.attachment_id))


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
            DuetPendingSend.status.in_((CHECKING, "pending", "approved", "sending",
                                        OWN_QUEUED, OWN_SENDING)),
            DuetPendingSend.expires_at <= now))).all()
        await duet_media.clean(db)
        expired = []
        for row in rows:
            final = "unknown" if row.status in ("sending", OWN_SENDING) else "expired"
            if await _move(db, row, row.status, final, decided_at=row.decided_at or now):
                expired.append(_snapshot(row))
        return expired


async def unannounced() -> list[Pending]:
    """Previews to show: never sent, or sent a minute ago without a receipt (one repeat)."""
    now, notice = utc_naive_now(), DuetPendingSend.notice_message_id
    async with get_session() as db:
        rows = (await db.scalars(select(DuetPendingSend).where(
            DuetPendingSend.status == "pending", DuetPendingSend.expires_at > now,
            or_(notice.is_(None), notice.between(_claimed_at(now - REPEAT_AFTER), SHOWN_AGAIN - 1)),
            # A file preview can take 90s plus the receipt and a second message with buttons.
            or_(notice.is_(None), DuetPendingSend.attachment_id.is_(None),
                notice >= _claimed_at(now - timedelta(minutes=3)))).order_by(
            DuetPendingSend.created_at))).all()
        return [_snapshot(r) for r in rows]


async def take_preview(item: Pending) -> bool:
    """Claim the preview before sending, once: a repeated pass must not show it every few seconds."""
    notice = DuetPendingSend.notice_message_id
    if item.notice_message_id is None:
        return await _mark(item, notice.is_(None), _claimed_at(utc_naive_now()))
    return await _mark(item, notice == item.notice_message_id, SHOWN_AGAIN)


async def untake_preview(item: Pending) -> bool:
    """Telegram refused it, nothing was shown: `item` is the snapshot from before the claim."""
    notice = DuetPendingSend.notice_message_id
    mine = notice < SHOWN_AGAIN if item.notice_message_id is None else notice == SHOWN_AGAIN
    return await _mark(item, mine, item.notice_message_id)


async def stuck(status: str, now: datetime) -> list[Pending]:
    """Messages to the owner that a stopped bot had taken and never settled, at most a day old."""
    taken = DuetPendingSend.decided_at
    async with get_session() as db:
        rows = await db.scalars(select(DuetPendingSend).where(
            DuetPendingSend.status == status, taken <= now - CLAIM_TIMEOUT, taken > now - MAX_RESULT_AGE))
        return [_snapshot(row) for row in rows]


async def requeue(item: Pending, status: str) -> bool:
    """Back to the queue, once: the mark makes the next attempt a repeat."""
    async with get_session() as db:
        done = await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == item.id, DuetPendingSend.status == item.status,
            DuetPendingSend.notice_message_id.is_(None)).values(status=status, notice_message_id=SHOWN_AGAIN))
        return done.rowcount == 1


def _claimed_at(at: datetime) -> int:
    return -int(at.replace(tzinfo=UTC).timestamp())


async def _mark(item: Pending, held: ColumnElement[bool], to: int | None) -> bool:
    async with get_session() as db:
        done = await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == item.id, DuetPendingSend.status == "pending", held).values(notice_message_id=to))
        return done.rowcount == 1


async def bot_file_ready(item: Pending) -> bool:
    """Re-check the grant after materialization and again before sending the buttons."""
    async with get_session() as db:
        row = await db.get(DuetPendingSend, item.id)
        if row is None or row.status != item.status or item.status not in ("pending", OWN_SENDING):
            return False
        if row.expires_at <= utc_naive_now():
            await _move(db, row, item.status, "expired")
        elif (row.grant_family != item.grant_family or row.payload_hash != item.payload_hash
              or not await family_may_send(db, item.grant_family)):
            await _move(db, row, item.status, "revoked")
        else:
            return True
        return False


async def original_shown(pending_id: str, message_id: int) -> bool:
    """Keep the document receipt even if the bot must retry the message with buttons."""
    async with get_session() as db:
        done = await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == pending_id, DuetPendingSend.status == "pending",
            DuetPendingSend.original_message_id.is_(None), DuetPendingSend.notice_message_id < 0,
            DuetPendingSend.expires_at > utc_naive_now()).values(original_message_id=message_id))
        return done.rowcount == 1


async def announced(pending_id: str, notice_message_id: int) -> None:
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).where(DuetPendingSend.id == pending_id).values(
            notice_message_id=notice_message_id))


async def _move(db: AsyncSession, row: DuetPendingSend, frm: str, to: str,
                **values: object) -> bool:
    if to in FINAL:
        values["text"] = None
    done = await db.execute(update(DuetPendingSend).where(
        DuetPendingSend.id == row.id, DuetPendingSend.status == frm).values(status=to, **values))
    if done.rowcount == 1 and to in FINAL and row.attachment_id:
        await duet_media.release(db, row.id)
    return done.rowcount == 1


async def decide(pending_id: str, notice_message_id: int, approve: bool) -> str:
    """One owner decision on the preview message: "approved", "cancelled", "revoked" or "stale"."""
    async with get_session() as db:
        row = await db.get(DuetPendingSend, pending_id)
        if (row is None or row.status != "pending"
                or (row.notice_message_id != notice_message_id
                    and (row.attachment_id or (row.notice_message_id or 0) >= 0))
                or row.expires_at <= utc_naive_now()):
            return "stale"
        if approve and not await family_may_send(db, row.grant_family):
            return "revoked" if await _move(db, row, "pending", "revoked") else "stale"
        outcome = "approved" if approve else "cancelled"
        moved = await _move(db, row, "pending", outcome, decided_at=utc_naive_now())
        return outcome if moved else "stale"


async def uncertain(pending_id: str, chat_id: int, text: str, attachment_id: str | None = None) -> bool:
    """The same text to the same chat already went out another time and its outcome is unknown."""
    return await _same_message(pending_id, chat_id, text, UNCERTAIN, attachment_id)


async def already_sent(pending_id: str, chat_id: int, text: str, attachment_id: str | None = None) -> bool:
    """The same text already reached the same chat another time."""
    return await _same_message(pending_id, chat_id, text, SENT, attachment_id)


async def _same_message(pending_id: str, chat_id: int, text: str, statuses: tuple[str, ...],
                        attachment_id: str | None) -> bool:
    async with get_session() as db:
        rows = await db.execute(select(
            DuetPendingSend.id, DuetPendingSend.reply_to, DuetPendingSend.payload_hash).where(
            DuetPendingSend.chat_id == chat_id, DuetPendingSend.id != pending_id,
            DuetPendingSend.status.in_(statuses)))
        return any(hmac.compare_digest(r.payload_hash, payload_hash(chat_id, r.reply_to, text, attachment_id))
                   for r in rows)


async def approve_checked(pending_id: str) -> bool:
    """checking → approved, once, after another coordinator's recorded check."""
    now = utc_naive_now()
    async with get_session() as db:
        row = await db.get(DuetPendingSend, pending_id)
        if row is None or row.status != CHECKING or row.expires_at <= now:
            return False
        if not await family_may_send(db, row.grant_family):
            await _move(db, row, CHECKING, "revoked")
            return False
        return await _move(db, row, CHECKING, "approved", decided_at=now, expires_at=now + TTL)


async def take_approved(pending_id: str) -> Pending | None:
    """approved → sending, once, while the grant family may still send; else None."""
    async with get_session() as db:
        row = await db.get(DuetPendingSend, pending_id)
        if row is None or row.status != "approved":
            return None
        if not await family_may_send(db, row.grant_family):
            await _move(db, row, "approved", "revoked")
            return None
        return _snapshot(row) if await _move(db, row, "approved", "sending") else None


async def final_check(pending_id: str) -> str | None:
    """Last gate right before Telegram: None if still sendable, else "revoked" or "expired"."""
    async with get_session() as db:
        row = await db.get(DuetPendingSend, pending_id)
        if row is None or row.status != "sending":
            return "revoked"
        if row.expires_at <= utc_naive_now():
            return "expired"
        if not await family_may_send(db, row.grant_family):
            return "revoked"
        return None


async def settle(pending_id: str, status: str, message_id: int | None = None) -> None:
    if status not in FINAL:
        raise ValueError(f"not a final status: {status}")
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).where(DuetPendingSend.id == pending_id).values(
            status=status, text=None, message_id=message_id))
        await duet_media.release(db, pending_id)
