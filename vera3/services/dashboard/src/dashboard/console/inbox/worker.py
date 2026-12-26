"""Включение разбора входящих, его пульс и сверка копии. Решения принимает `rapid`."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import mirror
from dashboard.console.inbox.policy import Row
from dashboard.console.studio_team import state as st
from dashboard.loops import pause

log = logging.getLogger(__name__)


async def configure(enabled: bool, days: int = 7) -> Row:
    async with st.atomic():
        old = await st.find("inbox", "config") or {}
        if old.get("enabled") == enabled:
            return old
        since = old.get("since") or (utc_naive_now() - timedelta(days=days)).isoformat()
        return await st.put("inbox", "config", {"enabled": enabled, "since": since,
                                                "fast_dispatch": old.get("fast_dispatch", False),
                                                "fast_since": old.get("fast_since"),
                                                "fast_paused": old.get("fast_paused", False),
                                                "unified_since": old.get("unified_since") or utc_naive_now().isoformat(),
                                                "detail": "Разбираю входящие" if enabled else "Автопостановка выключена"})


async def _watch() -> None:
    """Keeps the pulse of the fallback and compares the mirror with inbox_items. Decides nothing."""
    compared = None
    while True:
        try:
            await mirror.pulse()
            now = utc_naive_now()
            if compared is None or now - compared >= mirror.EVERY:
                compared = now
                await mirror.compare()
        except Exception as exc:
            log.warning("inbox watch: %s", type(exc).__name__)
        await pause(30)


async def loop() -> None:
    from dashboard.console.inbox.server import serve

    async with asyncio.TaskGroup() as group:
        group.create_task(serve())
        group.create_task(_watch())
