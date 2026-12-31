"""Exercise the packaged server before publishing its image."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastmcp import Client
from server import server


async def check() -> None:
    async with Client(server) as client:
        tools = await client.list_tools()
        names = {tool.name for tool in tools}
        search = next(tool for tool in tools if tool.name == "search_torrents")
        assert search.annotations and search.annotations.readOnlyHint is True
        assert names == {"search_torrents", "available_sources"}
        reply = await client.call_tool("available_sources", {})
        assert reply.content
        magnet = "magnet:?xt=urn:btih:" + "a" * 40
        find = AsyncMock(return_value=([
            SimpleNamespace(filename="WinRAR RU", source="thepiratebay.org",
                            magnet_link=magnet, seeders=2, leechers=1),
        ], [SimpleNamespace(source="thepiratebay.org", status="ok")]))
        with patch("server.search_torrents_detailed", find):
            reply = await client.call_tool("search_torrents", {"query": "WinRAR RU"})
            result = reply.data["results"][0]
            assert result["magnet_uri"] == magnet
            assert result["download_reference_status"] == "available"
            assert result["license"] == "unknown"
            with patch("server.get_http_headers", return_value={"x-vera-torrent-sources": "off"}):
                calls = find.await_count
                disabled = await client.call_tool("search_torrents", {"query": "WinRAR"})
                assert disabled.data == {"results": [], "sources": []}
                assert find.await_count == calls


if __name__ == "__main__":
    asyncio.run(check())
