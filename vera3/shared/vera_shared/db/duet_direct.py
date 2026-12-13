"""Owner notices about Claude Duet's direct sends, kept in telegram_duet_pending.

A direct send needs no button, but the owner still hears about each one in Vera's bot.
Only the first PREVIEW_CHARS characters are kept, encrypted like a pending send, and only
until the bot shows the notice; the audit journal never holds text.
"""
from __future__ import annotations

import secrets

from sqlalchemy import select, update

from vera_shared import crypto
from vera_shared.db import duet_pending as pending
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetPendingSend
from vera_shared.timeutil import utc_naive_now

PREVIEW_CHARS = 80
NOTICE = "direct_notice"
SHOWN = "direct_shown"


def configured() -> bool:
    """Without the secret the owner could not be notified, so direct sends are refused."""
    try:
        pending._key()
    except pending.SecretMissing:
        return False
    return True


def preview(text: str) -> str:
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS] + "…"


async def record_notice(client_id: str, grant_family: str, chat_id: int, chat_title: str,
                        reply_to: int | None, text: str, message_id: int) -> str:
    short = preview(text)
    now = utc_naive_now()
    row = DuetPendingSend(id=secrets.token_hex(16), client_id=client_id, grant_family=grant_family,
                          chat_id=chat_id, chat_title=chat_title[:256], reply_to=reply_to,
                          text=crypto.encrypt(short, secret=pending._key()),
                          payload_hash=pending.payload_hash(chat_id, reply_to, short),
                          status=NOTICE, created_at=now, expires_at=now, decided_at=now,
                          message_id=message_id)
    async with get_session() as db:
        db.add(row)
        await db.flush()
        return row.id


async def unshown() -> list[pending.Pending]:
    async with get_session() as db:
        rows = (await db.scalars(select(DuetPendingSend).where(
            DuetPendingSend.status == NOTICE).order_by(DuetPendingSend.created_at))).all()
        return [pending._snapshot(r) for r in rows]


async def shown(notice_id: str, notice_message_id: int) -> None:
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == notice_id, DuetPendingSend.status == NOTICE).values(
            status=SHOWN, text=None, notice_message_id=notice_message_id))
