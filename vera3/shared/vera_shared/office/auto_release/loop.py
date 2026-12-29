"""Такт выпуска раз в минуту. Пустой OFFICE_AUTO_RELEASE: ни базы, ни GitHub, ни правок карточек."""
from __future__ import annotations

import asyncio
import logging

import httpx
from sqlalchemy import text

from vera_shared.db.engine import get_engine
from vera_shared.office.auto_release import flow, hand_in
from vera_shared.office.auto_release.config import switched_on
from vera_shared.office.auto_release.github import GitHub
from vera_shared.office.executors.broker_pr import TIMEOUT_S, _token, github_headers

log = logging.getLogger(__name__)
EVERY_S = 60
LOCK_ID = 0x52454C45


async def tick(transport: httpx.AsyncBaseTransport | None = None) -> None:
    if not switched_on():
        return
    if (token := _token()) is None:
        log.error("auto release: no GitHub token file")
        return
    await hand_in.sweep()
    async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=transport, headers=github_headers(token)) as client:
        await flow.advance(GitHub(client))


async def _alone() -> None:
    """При выкладке старый и новый бот работают вместе, а слияние просит только один."""
    async with get_engine().connect() as conn:
        if not await conn.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_ID}):
            return
        try:
            await conn.commit()
            await tick()
        finally:
            await conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": LOCK_ID})
            await conn.commit()


async def run_forever() -> None:
    while True:
        try:
            if switched_on():
                await _alone()
        except Exception as exc:
            log.warning("auto release: %s", type(exc).__name__)
        await asyncio.sleep(EVERY_S)
