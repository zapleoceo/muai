"""Read official distribution directories, never torrent payloads."""
from __future__ import annotations

import asyncio
import logging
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
        self.metadata: dict[str, tuple[str | None, str | None]] = {}
        self.name = ""
        self.cells: list[str] = []
        self.in_cell = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.name = ""
            self.cells = []
        elif tag == "td":
            self.in_cell = True
            self.cells.append("")
        elif tag == "a":
            self.links.extend(value for key, value in attrs if key == "href" and value)
            for key, value in attrs:
                if key == "href" and value and value.endswith(".iso"):
                    self.name = value

    def handle_data(self, data: str) -> None:
        if self.in_cell and self.cells:
            self.cells[-1] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "td":
            self.in_cell = False
        elif tag == "tr" and self.name and len(self.cells) >= 4:
            date, size = (cell.strip() for cell in self.cells[2:4])
            self.metadata[self.name] = (
                size if re.fullmatch(r"[0-9]+(?:[.][0-9]+)?[KMGT]?", size) else None,
                date if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}", date) else None,
            )


def _catalog(query: str) -> tuple[str, str, str] | None:
    words = ["amd64" if w in {"x86_64", "x86-64"} else w for w in query.lower().split()]
    if "ubuntu" in words and "server" in words:
        version = next((w for w in words if re.fullmatch(r"\d{2}\.\d{2}(?:\.\d+)?", w)), None)
        if version and set(words) <= {"ubuntu", version, "lts", "server", "amd64"}:
            series = ".".join(version.split(".")[:2])
            suffix = r"(?:\.\d+)?" if version == series else ""
            return (
                OFFICIAL_SOURCES[0], f"https://releases.ubuntu.com/{series}/",
                rf"ubuntu-{re.escape(version)}{suffix}-live-server-amd64\.iso\.torrent",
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


async def search_official(
    query: str, enabled: tuple[str, ...] = OFFICIAL_SOURCES,
) -> tuple[list[SimpleNamespace], list[SimpleNamespace]]:
    catalog = _catalog(query)
    if catalog is None or catalog[0] not in enabled:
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
    if names and source == OFFICIAL_SOURCES[1]:
        try:
            async with asyncio.timeout(5):
                parser.feed(await _listing(url.replace("/bt-cd/", "/iso-cd/")))
        except (TimeoutError, httpx.HTTPError, ValueError):
            logging.getLogger(__name__).warning("Debian ISO metadata directory unavailable")
    rows = []
    for name in names:
        filename = name.removesuffix(".torrent")
        size, date = parser.metadata.get(filename, (None, None))
        rows.append(SimpleNamespace(
            filename=filename, source=source, category="Software", size=size,
            seeders=None, leechers=None, date=date, magnet_link=None,
            torrent_url=urljoin(url, name), provenance="official_distribution",
        ))
    return rows, [SimpleNamespace(source=source, status="ok" if rows else "empty")]
