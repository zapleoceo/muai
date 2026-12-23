"""Messages to the owner himself in telegram_duet_pending, kept apart from sends to other people.

QUEUED → SENDING → sent | unknown, or rejected, revoked, failed, expired. `take` is the last gate:
the row must still be addressed to the current owner, intact, and its grant family alive.
"""
from __future__ import annotations

from dataclasses import replace

from sqlalchemy import select, update

from vera_shared import telegram_duet as duet
from vera_shared.db import duet_pending as pending
from vera_shared.db.duet_grants import family_may_send
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetPendingSend
from vera_shared.timeutil import utc_naive_now

QUEUED, SENDING = pending.OWN_QUEUED, pending.OWN_SENDING
_PUBLIC = {QUEUED: "queued", SENDING: "sending"}


def public_status(status: str) -> str:
    return _PUBLIC.get(status, status)


async def queue(key: str, chat_title: str) -> None:
    """A claimed direct request becomes a message for the bot to deliver."""
    async with get_session() as db:
        done = await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == key, DuetPendingSend.status == "direct_claimed").values(
            status=QUEUED, chat_title=chat_title, expires_at=utc_naive_now() + pending.CHECK_TTL))
        if done.rowcount != 1:
            raise RuntimeError("claimed request is gone")


async def queued() -> list[str]:
    async with get_session() as db:
        return list(await db.scalars(select(DuetPendingSend.id).where(
            DuetPendingSend.status == QUEUED, DuetPendingSend.expires_at > utc_naive_now()).order_by(
            DuetPendingSend.created_at)))


async def take(key: str, owner_id: int) -> pending.Pending | None:
    """The message to send now, once. One that may not go out is closed and comes with its refusal."""
    async with get_session() as db:
        row = await db.get(DuetPendingSend, key)
        if row is None or row.status != QUEUED:
            return None
        item = pending._snapshot(row)
        if item.expires_at <= utc_naive_now():
            to = "expired"
        elif item.chat_id != owner_id or not pending.intact(item):
            to = "rejected"
        elif not (await family_may_send(db, item.grant_family)
                  or await family_may_send(db, item.grant_family, duet.DIRECT)):
            to = "revoked"
        else:
            to = SENDING
        moved = await pending._move(db, row, QUEUED, to, decided_at=utc_naive_now())
        return replace(item, status=to, text=item.text if to == SENDING else None) if moved else None


async def untake(key: str) -> None:
    """Telegram clearly refused for now: nothing was shown, so the next pass may try again."""
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == key, DuetPendingSend.status == SENDING).values(status=QUEUED))
