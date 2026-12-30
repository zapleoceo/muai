"""Read official distribution directories, never torrent payloads."""
from __future__ import annotations

import asyncio
import re
from html.parser import HTMLParser
from types import SimpleNamespace
from urllib.parse import urljoin

import httpx

OFFICIAL_SOURCES = ("releases.ubuntu.com", "cdimage.debian.org")
MAX_BYTES = 1024 * 1024


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.links.extend(value for key, value in attrs if key == "href" and value)


def _catalog(query: str) -> tuple[str, str, str] | None:
    words = query.lower().split()
    if "ubuntu" in words and "server" in words:
        version = next((w for w in words if re.fullmatch(r"\d{2}\.\d{2}", w)), None)
        if version and set(words) <= {"ubuntu", version, "lts", "server", "amd64"}:
            return (
                OFFICIAL_SOURCES[0], f"https://releases.ubuntu.com/{version}/",
                rf"ubuntu-{re.escape(version)}(?:\.\d+)?-live-server-amd64\.iso\.torrent",
            )
    if set(words) in ({"debian", "netinst"}, {"debian", "netinst", "amd64"}):
        return (
            OFFICIAL_SOURCES[1], "https://cdimage.debian.org/debian-cd/current/amd64/bt-cd/",
            r"debian-\d+(?:\.\d+)*-amd64-netinst\.iso\.torrent",
        )
    return None


async def _listing(url: str) -> str:
    async with (
        httpx.AsyncClient(timeout=10, follow_redirects=False) as client,
        client.stream("GET", url) as response,
    ):
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > MAX_BYTES:
                raise ValueError("Official directory exceeds size limit")
        return data.decode("utf-8")


async def search_official(query: str) -> tuple[list[SimpleNamespace], list[SimpleNamespace]]:
    catalog = _catalog(query)
    if catalog is None:
        return [], []
    source, url, pattern = catalog
    try:
        async with asyncio.timeout(12):
            html = await _listing(url)
    except (TimeoutError, httpx.TimeoutException):
        return [], [SimpleNamespace(source=source, status="timeout")]
    except (httpx.HTTPError, ValueError):
        return [], [SimpleNamespace(source=source, status="error")]
    parser = _Links()
    parser.feed(html)
    names = dict.fromkeys(link for link in parser.links if re.fullmatch(pattern, link))
    rows = [SimpleNamespace(
        filename=name.removesuffix(".torrent"), source=source, category="Software",
        size=None, seeders=None, leechers=None, date=None, magnet_link=None,
        torrent_url=urljoin(url, name), provenance="official_distribution",
    ) for name in names]
    return rows, [SimpleNamespace(source=source, status="ok" if rows else "empty")]
