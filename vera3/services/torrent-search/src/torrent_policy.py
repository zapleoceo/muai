"""Only send public distribution names and return matching installer metadata."""
from __future__ import annotations

import asyncio
import json
import re

import httpx

_RELEASES = {
    "ubuntu": re.compile(r"ubuntu-\d{2}\.\d{2}(?:\.\d+)?-desktop-amd64\.iso", re.I),
    "debian": re.compile(r"debian-\d+\.\d+\.\d+-amd64-netinst\.iso", re.I),
}


async def search(client: httpx.AsyncClient, query: str) -> list[str]:
    pattern = _RELEASES.get(query)
    if pattern is None:
        raise ValueError("Choose ubuntu or debian")
    async with asyncio.timeout(35):
        response = await client.post("/torrent/search", params={"query": query, "max_items": 40})
    response.raise_for_status()
    outcomes = json.loads(response.headers["X-Search-Outcomes"])
    if not any(row["status"] in {"ok", "empty"} for row in outcomes):
        raise RuntimeError("Search source unavailable")
    return sorted({
        row["filename"] for row in response.json()
        if pattern.fullmatch(row["filename"])
    })[:20]
