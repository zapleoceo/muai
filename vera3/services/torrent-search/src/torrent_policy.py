"""Expose source-provided download references without downloading content."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from reference_safety import download_reference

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
    try:
        async with asyncio.timeout(TIMEOUT_S):
            found, outcomes = await find(_cleaned(query), limit)
    except TimeoutError as exc:
        raise RuntimeError("Search sources timed out before the Hub deadline") from exc
    if outcomes and not any(outcome.status in ("ok", "empty") for outcome in outcomes):
        raise RuntimeError(
            "Every search source is unavailable: "
            + ", ".join(f"{o.source}={o.status}" for o in outcomes)
        )
    return {
        "results": [_result(row) for row in found[:limit]],
        "sources": [{"source": outcome.source, "status": outcome.status} for outcome in outcomes],
    }


def _result(row: Any) -> dict[str, Any]:
    refs = download_reference({"torrent_url": getattr(row, "torrent_url", None),
                               "magnet_uri": getattr(row, "magnet_link", None)})
    torrent_url, magnet_uri = refs["torrent_url"], refs["magnet_uri"]
    return {
        "name": row.filename,
        **{key: getattr(row, key, None) for key in FIELDS},
        "license": "unknown",
        "magnet_uri": magnet_uri,
        "torrent_url": torrent_url,
        "download_reference_status": "available" if torrent_url or magnet_uri else "unavailable",
        "provenance": getattr(row, "provenance", "unverified_index"),
    }
