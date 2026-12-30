"""Админка MCP-хаба (/hub) и атрибуция агента за хабом в /mcp."""
from __future__ import annotations

import pytest
from dashboard.app import app
from dashboard.auth import COOKIE_NAME
from fastapi.testclient import TestClient
from hub_support import HUB_KEY, SECRET
from vera_hub.auth import AgentAuth
from vera_mcp.hub_delegate import delegated_client

client = TestClient(app)
SAME_ORIGIN = {"Sec-Fetch-Site": "same-origin"}
UPSTREAM = {"project": "aib", "slug": "video", "title": "Broker video", "transport": "http",
            "url": "https://aib.example/mcp/video", "auth_kind": "bearer", "enabled": "on",
            "timeout_s": "30", "max_concurrency": "2", "secret": SECRET}


def _cookie() -> dict[str, str]:
    from dashboard.auth_routes import _set_session_cookie
    from starlette.responses import Response
    resp = Response()
    _set_session_cookie(resp)
    return {COOKIE_NAME: resp.headers["set-cookie"].split(";")[0].split("=", 1)[1]}


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)










def test_delegated_client_only_for_hub_token(monkeypatch):
    hdr = [(b"x-vera-hub-agent", b"dot")]
    assert delegated_client("hub", hdr) == "dot", "агент за хабом — тот же агент"
    assert delegated_client("claude", hdr) == "claude", "чужой токен заголовком не меняется"
    assert delegated_client("hub", [(b"x-vera-hub-agent", b"Evil/../x")]) == "hub"
    assert delegated_client("hub", [(b"x-vera-hub-agent", b"hub/dot")]) == "hub"
    assert delegated_client("hub", []) == "hub"
    monkeypatch.setenv("HUB_DELEGATE_CLIENTS", "gateway")
    assert delegated_client("hub", hdr) == "hub"


@pytest.mark.asyncio
async def test_agent_auth_caches_and_rejects_bad_headers():
    lookups: list[str] = []
    touched: list[int] = []

    class Row:
        id, name, allow = 1, "probe", ["sniffer"]

    async def lookup(token):
        lookups.append(token)
        return Row() if token == "vhub_good" else None

    async def touch(agent_id):
        touched.append(agent_id)
    auth = AgentAuth(lookup, touch)
    assert (await auth.resolve("Bearer vhub_good")).allow == ("sniffer",)
    assert (await auth.resolve("Bearer vhub_good")).name == "probe"
    assert lookups == ["vhub_good"] and touched == [1]
    assert await auth.resolve("Bearer bad") is None
    assert await auth.resolve("Bearer bad") is None
    assert lookups == ["vhub_good", "bad"]
    for header in (None, "", "Basic good", "Bearer ", "Bearer " + "x" * 300):
        assert await auth.resolve(header) is None


@pytest.mark.asyncio
async def test_torrent_source_settings_round_trip(sqlite_db):
    from dashboard.console.vera.hub_admin import (
        UpstreamBody,
        vera_hub_admin,
        vera_hub_upstream,
    )
    from vera_hub.upstreams import Upstream
    from vera_shared.hub.repo_upstreams import list_upstreams

    body = UpstreamBody(project="vera", slug="torrent", url="http://torrent-search:8000/mcp",
                        torrent_sources=["uindex.org", "cdimage.debian.org"])
    await vera_hub_upstream(body)
    saved, = await list_upstreams()
    body.id = saved.id
    assert Upstream.of(saved).torrent_sources == tuple(body.torrent_sources)
    for order in ([], ["cdimage.debian.org", "uindex.org"]):
        body.torrent_sources = order
        await vera_hub_upstream(body)
        view, = (await vera_hub_admin())["upstreams"]
        assert view["torrent_sources"] == order
