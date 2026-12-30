"""Combine independent metadata sources within one connector."""
from __future__ import annotations

import asyncio
import re
from typing import Any

from official_sources import OFFICIAL_SOURCES, search_official
from torrent_policy import Find


async def find_sources(
    find: Find, query: str, limit: int, enabled: tuple[str, ...] | None = None,
) -> tuple[list[Any], list[Any]]:
    catalogs = OFFICIAL_SOURCES if enabled is None else enabled
    indexed, official = await asyncio.gather(find(query, limit), search_official(query, catalogs))
    rows, outcomes = indexed
    words = query.lower().split()
    if "ubuntu" in words and "server" in words:
        version = next((w for w in words if re.fullmatch(r"\d{2}\.\d{2}\.\d+", w)), None)
        if version:
            exact = re.compile(rf"(?<![\d.]){re.escape(version)}(?!\d|\.\d)")
            rows = [row for row in rows if exact.search(row.filename)]
    official_rows, official_outcomes = official
    results = [*official_rows, *rows]
    if enabled is not None:
        ranks = {name: rank for rank, name in enumerate(enabled)}
        results.sort(key=lambda row: ranks.get(row.source, len(ranks)))
    return results, [*outcomes, *official_outcomes]
