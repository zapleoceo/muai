"""One fair queue per watchdog, independent of the number of open tabs."""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import timedelta

from vera_shared.timeutil import utc_naive_now

from dashboard.console import github_facts, office_qa_github, revision_repo

log = logging.getLogger(__name__)
_next = 0.0


async def sync() -> None:
    global _next
    clock = asyncio.get_running_loop().time
    if clock() < _next:
        return
    authenticated = bool(os.environ.get("GITHUB_TOKEN", "").strip())
    pairs = await revision_repo.pending(utc_naive_now() - timedelta(minutes=5))
    if not pairs:
        return
    _next = clock() + (45 if authenticated else 1200)
    for pair, candidates in pairs[:4 if authenticated else 1]:
        now = utc_naive_now()
        try:
            async with asyncio.timeout(8):
                facts = await github_facts.read(*pair)
        except (TimeoutError, office_qa_github.Later, office_qa_github.Missing,
                KeyError, TypeError, ValueError, AttributeError) as exc:
            log.warning("GitHub board %s unavailable (%s)", pair, type(exc).__name__)
            await revision_repo.save(pair, now, None, candidates)
            if isinstance(exc, office_qa_github.Later):
                _next = max(_next, clock() + exc.seconds)
                break
        else:
            await revision_repo.save(pair, now, facts, candidates)
