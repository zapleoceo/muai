"""Combine independent metadata sources within one connector."""
from __future__ import annotations

import asyncio
from typing import Any

from official_sources import search_official
from torrent_policy import Find


async def find_sources(find: Find, query: str, limit: int) -> tuple[list[Any], list[Any]]:
    indexed, official = await asyncio.gather(find(query, limit), search_official(query))
    rows, outcomes = indexed
    official_rows, official_outcomes = official
    return [*official_rows, *rows], [*outcomes, *official_outcomes]
