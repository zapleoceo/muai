"""Exercise the packaged server before publishing its image."""
from __future__ import annotations

import asyncio

from fastmcp import Client
from server import server


async def check() -> None:
    async with Client(server) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert names == {"search_torrents", "available_sources"}
        reply = await client.call_tool("available_sources", {})
        assert reply.content


if __name__ == "__main__":
    asyncio.run(check())
