from __future__ import annotations

from datetime import datetime

import httpx
import pytest
from dashboard.console.department import public_news as news


def test_saturday_cutoff() -> None:
    before = datetime(2026, 12, 26, 10, 59, tzinfo=news.ICT)
    boundary = before.replace(hour=11, minute=0)
    assert news.edition_end(before).day == 19
    assert news.edition_end(boundary) == boundary


@pytest.mark.asyncio
async def test_public_news_filtered(monkeypatch: pytest.MonkeyPatch) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "hn.algolia.com"
        assert "authorization" not in request.headers
        filters = request.url.params["numericFilters"]
        first = int(filters.split(",")[0].split("=")[1])
        hit = {"objectID": "123", "title": "Local fixture", "created_at_i": first}
        return httpx.Response(200, json={"hits": [hit, {**hit, "created_at_i": first - 1},
                                                  {**hit, "objectID": "../private"}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(news.httpx, "AsyncClient",
                        lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    row, = await news.search("AI")
    assert row["url"] == "https://news.ycombinator.com/item?id=123"
