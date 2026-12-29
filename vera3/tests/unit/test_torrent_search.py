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
        "leechers": 1, "date": "2026-12-01", "license": "unknown"}
    assert [row["source"] for row in reply["results"]] == ["one", "two"]
    assert "magnet" not in str(reply) and "https://" not in str(reply)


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
