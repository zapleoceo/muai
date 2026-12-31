"""Read only configured torrent indexes, without publisher fallbacks."""
from __future__ import annotations

from typing import Any

from torrent_policy import Find


async def find_sources(
    find: Find, query: str, limit: int, enabled: tuple[str, ...] | None = None,
) -> tuple[list[Any], list[Any]]:
    rows, outcomes = await find(query, limit)
    if enabled is not None:
        ranks = {name: rank for rank, name in enumerate(enabled)}
        rows = [row for row in rows if row.source in ranks]
        rows.sort(key=lambda row: ranks[row.source])
    return rows, outcomes
