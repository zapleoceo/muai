"""Expose the upstream package through a search-only MCP surface."""
from __future__ import annotations

from typing import Any

from fastmcp import FastMCP
from official_sources import OFFICIAL_SOURCES
from search_sources import find_sources
from torrent_policy import search
from torrent_search.wrapper import TorrentSearchApi

server = FastMCP("Vera torrent search")
api = TorrentSearchApi()


async def _find(query: str, limit: int) -> tuple[list[Any], list[Any]]:
    return await find_sources(api.search_torrents_with_outcomes, query, limit)


@server.tool(annotations={"readOnlyHint": True})
async def search_torrents(query: str, limit: int = 20) -> dict[str, Any]:
    """Search torrent indexes by name. Returns name, source, category, size, seeders, leechers and date.

    Returns source-provided magnet_uri or official torrent_url in the same response.
    Missing references are marked unavailable. No content is downloaded. Licenses remain unknown;
    official_distribution identifies publisher provenance, not a license. Use legal material.
    `sources` distinguishes empty, timeout and error responses.
    """
    return await search(_find, query, limit)


@server.tool
async def available_sources() -> list[str]:
    """List search indexes and official distribution catalogs."""
    return [*api.available_sources(), *OFFICIAL_SOURCES]


if __name__ == "__main__":
    server.run(transport="http", host="0.0.0.0", port=8000)
