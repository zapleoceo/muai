"""Expose the upstream package through a search-only MCP surface."""
from __future__ import annotations

from typing import Any

from fastmcp import FastMCP
from torrent_policy import search
from torrent_search.wrapper import TorrentSearchApi

server = FastMCP("Vera torrent search")
api = TorrentSearchApi()


@server.tool
async def search_torrents(query: str, limit: int = 20) -> dict[str, Any]:
    """Search torrent indexes by name. Returns name, source, category, size, seeders, leechers and date, best seeded first.

    Metadata only: no magnet, link or download. The license of a result is not checked. Use it for material
    that may be shared legally. `sources` shows which indexes answered.
    """
    return await search(api.search_torrents_with_outcomes, query, limit)


@server.tool
async def available_sources() -> list[str]:
    """List the configured torrent search indexes."""
    return api.available_sources()


if __name__ == "__main__":
    server.run(transport="http", host="0.0.0.0", port=8000)
