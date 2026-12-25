"""Атомарное погашение кода входа и подписи Telegram."""
from __future__ import annotations

import hashlib
from datetime import timedelta

from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import (
    ConsoleSsoRedemptionRow,
    TelegramLoginRedemptionRow,
)
from vera_shared.timeutil import utc_naive_now

KEEP = timedelta(days=1)


async def redeem(code: str) -> bool:
    """True только для первого предъявления кода, в том числе при параллельных запросах."""
    return await _first_use(ConsoleSsoRedemptionRow(code_sha256=_digest(code)))


async def redeem_signature(signature: str) -> bool:
    """То же для подписи Telegram: она общая для входа дашборда и пульта."""
    return await _first_use(TelegramLoginRedemptionRow(signature_sha256=_digest(signature)))


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def _first_use(row: ConsoleSsoRedemptionRow | TelegramLoginRedemptionRow) -> bool:
    table = type(row)
    row.redeemed_at = utc_naive_now()
    try:
        async with get_session() as s:
            await s.execute(delete(table).where(table.redeemed_at < row.redeemed_at - KEEP))
            s.add(row)
    except IntegrityError:
        return False
    return True
