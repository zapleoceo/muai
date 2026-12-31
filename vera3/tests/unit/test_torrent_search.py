from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from torrent_policy import MAX_ITEMS, search

pytestmark = pytest.mark.asyncio


def _row(name: str, source: str) -> SimpleNamespace:
    return SimpleNamespace(
        filename=name, source=source, category="Video", size="691 MB", seeders=12, leechers=1, date="2026-12-01",
        magnet_link="magnet:?xt=urn:btih:" + "a" * 40, page_url="https://index.example/1", id="x")


def _find(rows: list[Any], **statuses: str) -> Any:
    async def find(query: str, limit: int) -> tuple[list[Any], list[Any]]:
        find.asked = query, limit
        return rows, [SimpleNamespace(source=name, status=status, rows=0) for name, status in statuses.items()]

    return find


async def test_any_material_is_found_in_every_source() -> None:
    find = _find([_row("Big Buck Bunny 1080p", "one"), _row("Public domain audiobook", "two")], one="ok", two="ok")
    reply = await search(find, "  big   buck bunny ", 20)
    assert find.asked == ("big buck bunny", 20)
    assert reply["results"][0] == {
        "name": "Big Buck Bunny 1080p", "source": "one", "category": "Video", "size": "691 MB", "seeders": 12,
        "leechers": 1, "date": "2026-12-01", "license": "unknown",
        "magnet_uri": "magnet:?xt=urn:btih:" + "a" * 40, "torrent_url": None,
        "download_reference_status": "available", "provenance": "unverified_index"}
    assert [row["source"] for row in reply["results"]] == ["one", "two"]
    assert "page_url" not in str(reply) and "https://index.example" not in str(reply)


async def test_one_failed_source_does_not_hide_the_others() -> None:
    reply = await search(_find([_row("Sintel", "one")], one="ok", two="error"), "sintel", 5)
    assert len(reply["results"]) == 1 and {"source": "two", "status": "error"} in reply["sources"]


async def test_nothing_found_is_an_empty_answer() -> None:
    assert (await search(_find([], one="empty"), "sintel", 5))["results"] == []


@pytest.mark.parametrize("status", ["timeout", "error"])
async def test_no_source_answered_is_an_error(status: str) -> None:
    with pytest.raises(RuntimeError, match="unavailable"):
        await search(_find([], one=status, two=status), "sintel", 5)


@pytest.mark.parametrize("query, limit", [("", 5), ("a", 5), ("a" * 201, 5), ("a\x00b", 5), ("sintel", 0), ("sintel", MAX_ITEMS + 1)])
async def test_a_wrong_request_reaches_no_source(query: str, limit: int) -> None:
    find = _find([], one="ok")
    with pytest.raises(ValueError):
        await search(find, query, limit)
    assert not hasattr(find, "asked")


async def test_missing_reference_is_explicit_without_fabrication() -> None:
    row = _row("Sintel", "one")
    row.magnet_link = None
    row.id = "a" * 40
    reply = await search(_find([row], one="ok"), "sintel", 5)
    result = reply["results"][0]
    assert result["magnet_uri"] is None and result["torrent_url"] is None
    assert result["download_reference_status"] == "unavailable"
    assert result["license"] == "unknown"


async def test_official_torrent_reference_preserves_unknown_metadata() -> None:
    row = SimpleNamespace(filename="debian.iso", source="cdimage.debian.org",
                          torrent_url="https://cdimage.debian.org/debian.iso.torrent",
                          provenance="official_distribution")
    result = (await search(_find([row], official="ok"), "debian netinst", 5))["results"][0]
    assert result["torrent_url"] == row.torrent_url
    assert result["magnet_uri"] is None
    assert result["size"] is None and result["seeders"] is None
    assert result["license"] == "unknown"


async def test_overall_timeout_has_explicit_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import torrent_policy

    async def find(query: str, limit: int) -> Any:
        await asyncio.sleep(1)
    monkeypatch.setattr(torrent_policy, "TIMEOUT_S", 0.001)
    with pytest.raises(RuntimeError, match="timed out"):
        await search(find, "debian", 5)


async def test_source_links_are_not_inferred_and_unsafe_links_are_hidden() -> None:
    row = _row("WinRAR RU", "index")
    row.torrent_url = "https://index.example/actual.torrent"
    result = (await search(_find([row], index="ok"), "WinRAR RU", 5))["results"][0]
    assert result["torrent_url"] == row.torrent_url
    assert result["magnet_uri"] == row.magnet_link
    row.torrent_url = "https://127.1/a.torrent"
    row.magnet_link = "magnet:?xt=urn:btih:" + "a" * 40 + "&xs=http://localhost/private"
    result = (await search(_find([row], index="ok"), "WinRAR RU", 5))["results"][0]
    assert result["torrent_url"] is None and result["magnet_uri"] is None


async def test_public_udp_tracker_is_preserved() -> None:
    row = _row("WinRAR RU", "index")
    row.magnet_link += "&tr=udp%3A%2F%2Ftracker.example%3A6969%2Fannounce"
    result = (await search(_find([row], index="ok"), "WinRAR RU", 5))["results"][0]
    assert result["magnet_uri"] == row.magnet_link
