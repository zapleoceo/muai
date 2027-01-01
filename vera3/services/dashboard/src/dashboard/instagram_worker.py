"""Приём личного Instagram Direct в события. Выключен, пока INSTAGRAM_DIRECT не on."""
from __future__ import annotations

import asyncio
import logging

from vera_shared.instagram import direct
from vera_shared.timeutil import utc_naive_now

from dashboard.loops import pause

log = logging.getLogger(__name__)
INTERVAL_S = 600
#: После отказа Instagram не опрашивается чаще: вход общий с Хабом, частые повторы его теряют.
RETRY_S = 3600
DEADLINE_S = 120


async def loop() -> None:
    while True:
        rest = INTERVAL_S
        try:
            async with asyncio.timeout(DEADLINE_S):
                if added := await direct.collect(utc_naive_now()):
                    log.info("Instagram Direct: %d new", added)
        except Exception as exc:  # noqa: BLE001 — цикл переживает любой сбой прогона
            rest = RETRY_S
            log.warning("Instagram Direct: %s", exc.state if isinstance(exc, direct.DirectError) else type(exc).__name__)
        await pause(rest)
