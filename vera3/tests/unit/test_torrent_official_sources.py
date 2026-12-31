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


async def test_index_failure_never_falls_back_to_publishers(monkeypatch) -> None:
    from types import SimpleNamespace

    from search_sources import find_sources

    listing = pytest.fail
    monkeypatch.setattr(official_sources, "_listing", listing)

    async def indexes(query, limit):
        return [], [SimpleNamespace(source="index", status="error")]

    rows, outcomes = await find_sources(indexes, "Debian netinst", 1)
    assert rows == [] and outcomes[0].status == "error"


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


async def test_index_query_and_priority_are_preserved() -> None:
    from types import SimpleNamespace

    from search_sources import find_sources

    async def indexes(query, limit):
        assert query == "Русские сказки RU"
        return [SimpleNamespace(filename="one", source="first"),
                SimpleNamespace(filename="two", source="second")], []

    rows, _ = await find_sources(indexes, "Русские сказки RU", 20, ("second", "first"))
    assert [r.filename for r in rows] == ["two", "one"]
