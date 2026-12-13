"""Секреты пульта в БД: только зашифрованные значения, расшифровка — в cf_connect."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.timeutil import utc_naive_now


async def read(name: str) -> tuple[str, datetime] | None:
    async with get_session() as s:
        row = (await s.execute(select(ConsoleSecretRow).where(ConsoleSecretRow.name == name))
               ).scalar_one_or_none()
        return (row.value_enc, row.verified_at) if row else None


async def write(name: str, value_enc: str, verified_at: datetime) -> None:
    async with get_session() as s:
        row = await s.get(ConsoleSecretRow, name)
        if row is None:
            s.add(ConsoleSecretRow(name=name, value_enc=value_enc, verified_at=verified_at,
                                   updated_at=utc_naive_now()))
        else:
            row.value_enc, row.verified_at, row.updated_at = value_enc, verified_at, utc_naive_now()
        await s.commit()


async def remove(name: str) -> bool:
    async with get_session() as s:
        result = await s.execute(delete(ConsoleSecretRow).where(ConsoleSecretRow.name == name))
        await s.commit()
        return bool(result.rowcount)
