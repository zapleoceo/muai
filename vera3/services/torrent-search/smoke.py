"""Exercise the packaged server before publishing its image."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastmcp import Client
from server import api, server


async def check() -> None:
    async with Client(server) as client:
        tools = await client.list_tools()
        names = {tool.name for tool in tools}
        search = next(tool for tool in tools if tool.name == "search_torrents")
        assert search.annotations and search.annotations.readOnlyHint is True
        assert names == {"search_torrents", "available_sources"}
        reply = await client.call_tool("available_sources", {})
        assert reply.content
        find = AsyncMock(return_value=([], [SimpleNamespace(source="index", status="empty")]))
        listing = AsyncMock(return_value=(
            '<a href="debian-13.8.0-amd64-netinst.iso.torrent">Debian</a>'
        ))
        with (
            patch.object(api, "search_torrents_with_outcomes", find),
            patch("official_sources._listing", listing),
        ):
            reply = await client.call_tool("search_torrents", {"query": "Debian netinst"})
            result = reply.data["results"][0]
            assert result["torrent_url"].endswith("debian-13.8.0-amd64-netinst.iso.torrent")
            assert result["download_reference_status"] == "available"
            assert result["license"] == "unknown"


if __name__ == "__main__":
    asyncio.run(check())
