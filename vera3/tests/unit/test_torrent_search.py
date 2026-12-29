from __future__ import annotations

import json

import httpx
import pytest
from torrent_policy import search


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ok", "empty", "timeout", "error"])
async def test_search_result(status: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.params["query"] == "ubuntu"
        names = ["ubuntu-24.04-desktop-amd64.iso", "unexpected.iso"] if status == "ok" else []
        return httpx.Response(200, json=[{"filename": name} for name in names],
                              headers={"X-Search-Outcomes": json.dumps([{"status": status}])})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond),
                                 base_url="http://localhost") as client:
        with pytest.raises(ValueError):
            await search(client, "private text")
        if status in {"error", "timeout"}:
            with pytest.raises(RuntimeError, match="unavailable"):
                await search(client, "ubuntu")
        else:
            assert await search(client, "ubuntu") == (
                ["ubuntu-24.04-desktop-amd64.iso"] if status == "ok" else []
            )
