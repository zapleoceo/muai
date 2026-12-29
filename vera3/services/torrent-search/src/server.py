"""Expose the upstream package through a search-only MCP surface."""
from __future__ import annotations

import httpx
from fastmcp import FastMCP
from torrent_policy import search
from torrent_search.fastapi_server import app

server = FastMCP("Vera distribution search")


@server.tool
async def search_torrents(query: str) -> list[str]:
    """Find Linux installer ISO names. Choose ubuntu or debian."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        return await search(client, query)


@server.tool
async def available_sources() -> list[str]:
    """List the configured torrent search indexes."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        response = await client.get("/sources")
        response.raise_for_status()
        return response.json()


if __name__ == "__main__":
    server.run(transport="http", host="0.0.0.0", port=8000)
