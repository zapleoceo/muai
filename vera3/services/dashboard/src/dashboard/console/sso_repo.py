"""Атомарное погашение кода входа."""
from __future__ import annotations

import hashlib
from datetime import timedelta

from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleSsoRedemptionRow
from vera_shared.timeutil import utc_naive_now

KEEP = timedelta(days=1)


async def redeem(code: str) -> bool:
    """True только для первого предъявления кода, в том числе при параллельных запросах."""
    digest = hashlib.sha256(code.encode()).hexdigest()
    now = utc_naive_now()
    try:
        async with get_session() as s:
            await s.execute(delete(ConsoleSsoRedemptionRow)
                            .where(ConsoleSsoRedemptionRow.redeemed_at < now - KEEP))
            s.add(ConsoleSsoRedemptionRow(code_sha256=digest, redeemed_at=now))
    except IntegrityError:
        return False
    return True
