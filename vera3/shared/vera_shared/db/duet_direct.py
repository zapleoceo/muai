"""Claude Duet's direct sends, one row per request_id, in telegram_duet_pending.

The row is the send's idempotency record and the owner's notice at once. Its primary key
is derived from the client and the agent's request_id, so a retry, even a concurrent one,
finds the same row and never sends twice. Only the first PREVIEW_CHARS characters are
kept, encrypted like a pending send, and only until the bot shows the notice; the audit
journal never holds text.

Statuses: CLAIMED (claimed, may be in Telegram right now) → NOTICE (sent, notice due) →
SHOWING (the bot is sending it) → SHOWN (notice shown, text cleared), or NOTICE_UNKNOWN
when the bot got no answer from Telegram (never resent, so never doubled); UNKNOWN when Telegram's answer was lost. A claim
refused before Telegram is released so the same request_id can be tried again.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from vera_shared import crypto
from vera_shared.db import duet_pending as pending
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetPendingSend
from vera_shared.timeutil import utc_naive_now

PREVIEW_CHARS = 80
CLAIMED = "direct_claimed"
NOTICE = "direct_notice"
SHOWING = "direct_showing"
SHOWN = "direct_shown"
NOTICE_UNKNOWN = "direct_nt_unk"
UNKNOWN = "direct_unknown"


DELIVERED_TO_CHAT = (NOTICE, SHOWING, SHOWN, NOTICE_UNKNOWN)
_NOTICE_STATE = {NOTICE: "queued", SHOWING: "sending", SHOWN: "delivered",
                 NOTICE_UNKNOWN: "unknown"}


def owner_notice(status: str) -> str:
    """The owner's notice, apart from the send itself: queued, sending, delivered, unknown or none."""
    return _NOTICE_STATE.get(status, "none")


_OWN_STATE = {CLAIMED: "sending", NOTICE: "queued", SHOWING: "sending", SHOWN: "sent"}


def own_status(status: str) -> str:
    """A message to the owner himself: the bot's delivery is the send, there is no other one."""
    return _OWN_STATE.get(status, "unknown")


def send_view(status: str) -> str:
    """What happened to the message for its recipient."""
    if status in DELIVERED_TO_CHAT:
        return "sent"
    return "unknown" if status == UNKNOWN else "sending"


@dataclass(frozen=True)
class Claim:
    id: str
    fresh: bool
    status: str
    same_payload: bool
    message_id: int | None
    notice_message_id: int | None = None


def configured() -> bool:
    """Without the secret the owner could not be notified, so direct sends are refused."""
    try:
        pending._key()
    except pending.SecretMissing:
        return False
    return True


def preview(text: str) -> str:
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS] + "…"


def request_key(client_id: str, request_id: str) -> str:
    return hashlib.sha256(f"{client_id}\x00{request_id}".encode()).hexdigest()[:32]


async def claim(client_id: str, grant_family: str, request_id: str, chat_id: int,
                reply_to: int | None, text: str, *, whole: bool = False) -> Claim:
    """Atomically own this request_id, or report what an earlier attempt left.

    `whole` keeps the full text: the bot delivers it to the owner instead of a notice.
    """
    key, fingerprint, now = request_key(client_id, request_id), \
        pending.payload_hash(chat_id, reply_to, text), utc_naive_now()
    row = DuetPendingSend(id=key, client_id=client_id, grant_family=grant_family,
                          chat_id=chat_id, chat_title="", reply_to=reply_to,
                          text=crypto.encrypt(text if whole else preview(text), secret=pending._key()),
                          payload_hash=fingerprint, status=CLAIMED, created_at=now,
                          expires_at=now, decided_at=now)
    try:
        async with get_session() as db:
            db.add(row)
        return Claim(key, True, CLAIMED, True, None)
    except IntegrityError:
        async with get_session() as db:
            seen = await db.get(DuetPendingSend, key)
        if seen is None:
            raise
        return Claim(key, False, seen.status, seen.payload_hash == fingerprint, seen.message_id,
                     seen.notice_message_id)


async def release(key: str) -> None:
    """Refused before Telegram: nothing went out, so the request_id may be retried."""
    async with get_session() as db:
        await db.execute(delete(DuetPendingSend).where(
            DuetPendingSend.id == key, DuetPendingSend.status == CLAIMED))


async def mark_sent(key: str, chat_title: str, message_id: int | None) -> None:
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).where(DuetPendingSend.id == key).values(
            status=NOTICE, chat_title=chat_title[:256], message_id=message_id))


async def mark_unknown(key: str) -> None:
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == key, DuetPendingSend.status == CLAIMED).values(
            status=UNKNOWN, text=None))


async def unshown() -> list[pending.Pending]:
    async with get_session() as db:
        rows = (await db.scalars(select(DuetPendingSend).where(
            DuetPendingSend.status == NOTICE).order_by(DuetPendingSend.created_at))).all()
        return [pending._snapshot(r) for r in rows]


async def _move(notice_id: str, frm: str, to: str, **values: object) -> bool:
    async with get_session() as db:
        done = await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == notice_id, DuetPendingSend.status == frm).values(
            status=to, **values))
        return done.rowcount == 1


async def take_notice(notice_id: str) -> bool:
    """Claim the notice before the bot sends it, so a failed write after sending never repeats it."""
    return await _move(notice_id, NOTICE, SHOWING)


async def untake_notice(notice_id: str) -> None:
    """The bot could not send it: leave it due for the next pass."""
    await _move(notice_id, SHOWING, NOTICE)


async def notice_unknown(notice_id: str) -> None:
    """The bot got no answer from Telegram: the notice may have arrived, so it is not resent."""
    await _move(notice_id, SHOWING, NOTICE_UNKNOWN, text=None)


async def shown(notice_id: str, notice_message_id: int) -> None:
    await _move(notice_id, SHOWING, SHOWN, text=None, notice_message_id=notice_message_id)
