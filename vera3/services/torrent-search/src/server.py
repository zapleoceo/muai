"""Expose the upstream package through a search-only MCP surface."""
from __future__ import annotations

from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from official_sources import OFFICIAL_SOURCES
from search_sources import find_sources
from torrent_policy import search
from torrent_search.wrapper.api_client import SOURCES, display_source
from torrent_search.wrapper.scraper import search_torrents_detailed

server = FastMCP("Vera torrent search")
INDEX_KEYS = {display_source(key): key for key in SOURCES
              if display_source(key) in {"thepiratebay.org", "uindex.org", "1337x.to"}}


def _enabled() -> tuple[str, ...]:
    supported = (*OFFICIAL_SOURCES, *INDEX_KEYS)
    value = get_http_headers().get("x-vera-torrent-sources")
    if value is None:
        return supported
    return tuple(dict.fromkeys(source for source in value.split(",") if source in supported))


async def _find(query: str, limit: int) -> tuple[list[Any], list[Any]]:
    enabled = _enabled()
    keys = [INDEX_KEYS[source] for source in enabled if source in INDEX_KEYS]

    async def indexes(text: str, _limit: int) -> tuple[list[Any], list[Any]]:
        if not keys:
            return [], []
        rows, outcomes = await search_torrents_detailed(text.lower(), keys)
        for row in rows:
            row.source = display_source(row.source or "")
        rows.sort(key=lambda row: row.seeders + row.leechers, reverse=True)
        return rows, list(outcomes)

    return await find_sources(indexes, query, limit, enabled)


@server.tool(annotations={"readOnlyHint": True})
async def search_torrents(query: str, limit: int = 20) -> dict[str, Any]:
    """Search torrent indexes by name. Returns name, source, category, size, seeders, leechers and date.

    Returns a torrent_url for official publisher listings. Index download links are withheld.
    Missing references are marked unavailable. No content is downloaded. Licenses remain unknown;
    official_distribution identifies publisher provenance, not a license. Use legal material.
    `sources` distinguishes empty, timeout and error responses.
    """
    return await search(_find, query, limit)


@server.tool
async def available_sources() -> list[str]:
    """List search indexes and official distribution catalogs."""
    return list(_enabled())


if __name__ == "__main__":
    server.run(transport="http", host="0.0.0.0", port=8000)
