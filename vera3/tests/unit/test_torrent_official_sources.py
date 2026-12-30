from __future__ import annotations

from typing import Any

import httpx
import official_sources
import pytest
from official_sources import search_official

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(("query", "name", "source"), [
    ("Ubuntu 24.04 LTS server", "ubuntu-24.04.5-live-server-amd64.iso.torrent",
     "releases.ubuntu.com"),
    ("Debian netinst", "debian-13.8.0-amd64-netinst.iso.torrent", "cdimage.debian.org"),
])
async def test_official_links_come_from_directory(
    monkeypatch: pytest.MonkeyPatch, query: str, name: str, source: str,
) -> None:
    async def listing(url: str) -> str:
        return (f'<a href="{name}">image</a><a href="{name}">image</a>'
                '<a href="https://evil.example/other.iso.torrent">bad</a>'
                '<a href="../other.iso.torrent">parent</a>')
    monkeypatch.setattr(official_sources, "_listing", listing)
    rows, outcomes = await search_official(query)
    assert len(rows) == 1 and rows[0].torrent_url.endswith("/" + name)
    assert rows[0].source == source and rows[0].provenance == "official_distribution"
    assert rows[0].size is None and rows[0].seeders is None
    assert outcomes[0].status == "ok"


@pytest.mark.parametrize("html", ["", '<a href="other.iso.torrent">other</a>'])
async def test_empty_official_catalog(monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    async def listing(url: str) -> str:
        return html
    monkeypatch.setattr(official_sources, "_listing", listing)
    rows, outcomes = await search_official("Debian netinst")
    assert rows == [] and outcomes[0].status == "empty"


@pytest.mark.parametrize(("error", "status"), [
    (TimeoutError(), "timeout"), (httpx.ConnectError("offline"), "error"),
    (ValueError("too large"), "error"),
])
async def test_unavailable_catalog(
    monkeypatch: pytest.MonkeyPatch, error: Exception, status: str,
) -> None:
    async def listing(url: str) -> str:
        raise error
    monkeypatch.setattr(official_sources, "_listing", listing)
    rows, outcomes = await search_official("Debian netinst")
    assert rows == [] and outcomes[0].status == status


@pytest.mark.parametrize("query", ["Sintel", "Ubuntu 22.04 desktop", "debian netinst arm64"])
async def test_unrelated_queries_do_not_fetch_catalogs(query: str) -> None:
    assert await search_official(query) == ([], [])


async def test_listing_only_reads_bounded_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = []
    def respond(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, text="x" * (official_sources.MAX_BYTES + 1))
    original = httpx.AsyncClient
    def client(**kwargs: Any) -> httpx.AsyncClient:
        return original(transport=httpx.MockTransport(respond), **kwargs)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    rows, outcomes = await search_official("Debian netinst")
    assert not rows and outcomes[0].status == "error"
    assert len(asked) == 1 and asked[0].endswith("/bt-cd/")


async def test_official_survives_failed_indexes_and_respects_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from search_sources import find_sources
    from torrent_policy import search

    async def listing(url: str) -> str:
        return '<a href="debian-13.8.0-amd64-netinst.iso.torrent">Debian</a>'
    async def indexes(query: str, limit: int) -> Any:
        return [], [SimpleNamespace(source="index", status="error")]
    async def find(query: str, limit: int) -> Any:
        return await find_sources(indexes, query, limit)
    monkeypatch.setattr(official_sources, "_listing", listing)
    reply = await search(find, "Debian netinst", 1)
    assert len(reply["results"]) == 1
    assert reply["results"][0]["provenance"] == "official_distribution"
    assert {"source": "index", "status": "error"} in reply["sources"]


async def test_catalog_failure_keeps_index_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from search_sources import find_sources

    async def listing(url: str) -> str:
        raise httpx.ConnectError("offline")
    row = SimpleNamespace(filename="debian netinst", magnet_link="source magnet")
    async def indexes(query: str, limit: int) -> Any:
        return [row], [SimpleNamespace(source="index", status="ok")]
    monkeypatch.setattr(official_sources, "_listing", listing)
    rows, outcomes = await find_sources(indexes, "Debian netinst", 1)
    assert rows == [row] and rows[0].magnet_link == "source magnet"
    assert outcomes[-1].status == "error"


async def test_exact_release_and_iso_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    name = "ubuntu-24.04.5-live-server-amd64.iso"

    async def listing(url: str) -> str:
        assert url.endswith("/24.04/")
        return (
            f'<tr><td></td><td><a href="{name}">ISO</a></td>'
            '<td>2026-09-09 09:12</td><td>3.8G</td></tr>'
            f'<a href="{name}.torrent">torrent</a>'
            f'<a href="{name.replace(".5-", ".4-")}.torrent">older</a>'
            f'<a href="{name.replace("amd64", "arm64")}.torrent">ARM</a>'
        )

    monkeypatch.setattr(official_sources, "_listing", listing)
    rows, _ = await search_official("Ubuntu 24.04.5 Server x86_64")
    assert [(r.filename, r.size, r.date) for r in rows] == [(name, "3.8G", "2026-09-09 09:12")]
    missing, outcomes = await search_official("Ubuntu 24.04.6 Server")
    assert not missing and outcomes[0].status == "empty"
    assert await search_official("Ubuntu 24.04.5 Server arm64") == ([], [])
    assert await search_official("Ubuntu 24.04.5 Server", ()) == ([], [])


async def test_exact_release_rejects_nearby_index_versions() -> None:
    from types import SimpleNamespace

    from search_sources import find_sources

    async def indexes(query: str, limit: int) -> Any:
        return [SimpleNamespace(filename=f"ubuntu-{v}-server.iso", source="index")
                for v in ("24.04.4", "24.04.50", "24.04.5.1", "24.04.5")], []

    rows, _ = await find_sources(indexes, "Ubuntu 24.04.5 Server", 20, ("index",))
    assert [r.filename for r in rows] == ["ubuntu-24.04.5-server.iso"]


async def test_priority_applies_before_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from search_sources import find_sources
    from torrent_policy import search

    async def listing(url: str) -> str:
        return '<a href="debian-13.8.0-amd64-netinst.iso.torrent">Debian</a>'

    async def indexes(query: str, limit: int) -> Any:
        return [SimpleNamespace(filename="Debian netinst", source="index")], []

    async def find(query: str, limit: int) -> Any:
        return await find_sources(indexes, query, limit, ("index", "cdimage.debian.org"))

    monkeypatch.setattr(official_sources, "_listing", listing)
    reply = await search(find, "Debian netinst", 1)
    assert [row["source"] for row in reply["results"]] == ["index"]
