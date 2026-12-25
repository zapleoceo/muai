"""SQL поллера Gmail: какие письма уже забраны, какие аккаунты опрашивать,
статус аккаунта после прогона и карантин битых писем."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_sources import GmailAccountRow, GmailQuarantineRow
from vera_shared.ingest.gmail_ids import event_key, message_id
from vera_shared.timeutil import utc_naive_now


async def load_known_message_ids(ids: list[str], account: str | None = None) -> set[str]:
    stmt = select(EventRow.source_event_id).where(EventRow.source == "gmail")
    keys = ids
    if account is not None:
        stmt = stmt.where(EventRow.account == account)
        keys = ids + [event_key(account, mid) for mid in ids]
    async with get_session() as s:
        stored = await s.scalars(stmt.where(EventRow.source_event_id.in_(keys)))
        return {message_id(account, key) if account else key for key in stored}


async def load_pollable_accounts() -> list[GmailAccountRow]:
    # Пропускаем needs_reauth — токен мёртв, refresh бесполезен,
    # вернётся в опрос после переподключения через дашборд.
    async with get_session() as s:
        return list((await s.execute(
            select(GmailAccountRow)
            .where(GmailAccountRow.is_active.is_(True))
            .where(GmailAccountRow.needs_reauth.is_(False))
        )).scalars().all())


def _current(acc: GmailAccountRow):
    """A stale worker cannot advance a paused, reconnected or newer mailbox."""
    return (
        GmailAccountRow.id == acc.id,
        GmailAccountRow.email == acc.email,
        GmailAccountRow.refresh_token_enc == acc.refresh_token_enc,
        GmailAccountRow.is_active.is_(True),
        GmailAccountRow.needs_reauth.is_(False),
        GmailAccountRow.history_id == acc.history_id,
    )


async def still_current(acc: GmailAccountRow) -> bool:
    async with get_session() as s:
        return await s.scalar(select(GmailAccountRow.id).where(*_current(acc))) is not None


async def quarantine_message(acc: GmailAccountRow, mid: str, stage: str, reason: str) -> None:
    """Положить битое письмо в карантин (`gmail_quarantine`) или посчитать повтор.

    Без текста и адресов: номер письма, ящик, этап (`parse`/`insert`), тип ошибки.
    Сбой записи поднимается: тогда письмо по-старому держит курсор, но не теряется.
    """
    now = utc_naive_now()
    async with get_session() as s:
        row = await s.scalar(select(GmailQuarantineRow).where(
            GmailQuarantineRow.account_id == acc.id,
            GmailQuarantineRow.message_id == mid))
        if row is None:
            s.add(GmailQuarantineRow(account_id=acc.id, message_id=mid[:64], stage=stage[:16],
                                     reason=reason[:255], attempts=1,
                                     first_seen_at=now, last_seen_at=now))
        else:
            row.stage, row.reason = stage[:16], reason[:255]
            row.attempts += 1
            row.last_seen_at = now


async def mark_account_failed(acc: GmailAccountRow, error: str, *, needs_reauth: bool) -> None:
    async with get_session() as s:
        await s.execute(update(GmailAccountRow).where(*_current(acc)).values(
            last_error=error, needs_reauth=needs_reauth))


async def mark_account_polled(acc: GmailAccountRow, now: datetime, *, cursor: str | None) -> None:
    values: dict[str, Any] = {"last_ok_at": utc_naive_now(), "last_error": None}
    if cursor is not None:
        values.update(history_id=cursor, last_polled_at=now)
    async with get_session() as s:
        await s.execute(update(GmailAccountRow).where(*_current(acc)).values(**values))
