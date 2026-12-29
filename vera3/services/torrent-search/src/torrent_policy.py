"""Search metadata only: no magnet, no page link, no hash, so nothing here can start a download."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

MIN_QUERY, MAX_QUERY = 2, 200
MAX_ITEMS = 50
TIMEOUT_S = 35  # below the 40 seconds of the Hub, so the caller gets our reason
FIELDS = ("source", "category", "size", "seeders", "leechers", "date")
Find = Callable[[str, int], Awaitable[tuple[Any, Any]]]


def _cleaned(query: str) -> str:
    text = " ".join(query.split())
    if not MIN_QUERY <= len(text) <= MAX_QUERY or not text.isprintable():
        raise ValueError(f"Query must have {MIN_QUERY} to {MAX_QUERY} printable characters")
    return text


async def search(find: Find, query: str, limit: int) -> dict[str, Any]:
    if not 1 <= limit <= MAX_ITEMS:
        raise ValueError(f"Limit must be between 1 and {MAX_ITEMS}")
    async with asyncio.timeout(TIMEOUT_S):
        found, outcomes = await find(_cleaned(query), limit)
    if not any(outcome.status in ("ok", "empty") for outcome in outcomes):
        raise RuntimeError("Every search source is unavailable")
    return {
        "results": [{"name": row.filename, **{key: getattr(row, key) for key in FIELDS}, "license": "unknown"}
                    for row in found[:limit]],
        "sources": [{"source": outcome.source, "status": outcome.status} for outcome in outcomes],
    }
