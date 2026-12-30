"""Run the deterministic F5 rules on the single finance service."""
from __future__ import annotations

import asyncio
import logging

from vera_shared.db.engine import get_session
from vera_shared.finance import explain_pass, explain_view

from dashboard.console.finance import scope

log = logging.getLogger(__name__)
INTERVAL_SECONDS = 300


async def tick() -> int:
    async with get_session() as session:
        if not await explain_view.storage_available(session):
            return 0
    # Ответ владельца «и для следующих» пишется всегда; остальные правила — только при FINANCE_EXPLAIN=on.
    return await explain_pass.run_rules(scope.confirmed_refs, limit=explain_pass.LOOKBACK_LIMIT,
                                        answers_only=not explain_view.enabled())


async def loop() -> None:
    while True:
        try:
            written = await tick()
            if written:
                log.info("finance explanations written=%d", written)
        except Exception as exc:
            log.warning("finance explanations: %s", type(exc).__name__)
        await asyncio.sleep(INTERVAL_SECONDS)
