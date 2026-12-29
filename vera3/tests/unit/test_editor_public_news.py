from __future__ import annotations

from datetime import datetime

import httpx
import pytest
from dashboard.console.department import public_news as news
from fastapi import HTTPException
from vera_shared.beer_ai import edition_of

PLANNED = datetime(2026, 12, 26, 11, tzinfo=news.ICT)


def test_edition_belongs_to_the_planned_moment() -> None:
    assert edition_of(PLANNED) == "2026-12-26"
    assert edition_of(PLANNED.replace(hour=10, minute=59)) == "2026-12-19"
    assert edition_of(PLANNED.replace(year=2027, month=1, day=1)) == "2026-12-26"


def item(title: str, link: str, date: str) -> str:
    return (f"<item><title>{title}</title><link>{link}</link><pubDate>{date}</pubDate>"
            f"<description>&lt;p&gt;About {title}&lt;/p&gt;</description></item>")


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Synthetic feeds of the publishers and a synthetic Hacker News."""
    feed = "<rss><channel>" + "".join([
        item("Quiet", "https://openai.com/index/quiet", "Tue, 22 Dec 2026 10:00:00 GMT"),
        item("Launch", "https://openai.com/index/launch", "Wed, 23 Dec 2026 10:00:00 GMT"),
        item("Late", "https://openai.com/index/late", "Sat, 26 Dec 2026 04:00:00 GMT"),
        item("Old", "https://openai.com/index/old", "Sat, 19 Dec 2026 03:59:59 GMT"),
        item("Foreign", "https://example.com/launch", "Wed, 23 Dec 2026 10:00:00 GMT"),
    ]) + "</channel></rss>"
    votes = [{"objectID": "7", "url": "https://openai.com/index/launch/", "points": 90, "num_comments": 12},
             {"objectID": "8", "url": "https://openai.com/index/rumour", "points": 900, "num_comments": 1}]
    state = {"feeds": {"openai.com": feed}, "votes": votes, "hosts": []}

    def respond(request: httpx.Request) -> httpx.Response:
        state["hosts"].append(request.url.host)
        assert "authorization" not in request.headers
        if request.url.host == "hn.algolia.com":
            return httpx.Response(200, json={"hits": state["votes"]}) if state["votes"] else httpx.Response(500)
        body = state["feeds"].get(request.url.host)
        return httpx.Response(200, text=body) if body else httpx.Response(503)

    client = httpx.AsyncClient
    monkeypatch.setattr(news.httpx, "AsyncClient",
                        lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    return state


@pytest.mark.asyncio
async def test_releases_come_from_the_publisher_and_interest_is_separate(web: dict) -> None:
    found = await news.search(PLANNED)
    assert found["edition"] == "2026-12-26"
    assert [i["title"] for i in found["items"]] == ["Launch", "Quiet"]  # no HN-only rumour, no other host or week
    launch, quiet = found["items"]
    assert launch["url"] == "https://openai.com/index/launch" and launch["publisher"] == "OpenAI"
    assert launch["summary"] == "About Launch"
    assert launch["interest"] == {"points": 90, "comments": 12, "url": "https://news.ycombinator.com/item?id=7"}
    assert quiet["interest"] is None
    assert set(found["unavailable"]) == set(news.FEEDS) - {"OpenAI"}


@pytest.mark.asyncio
async def test_unknown_interest_does_not_hide_the_release(web: dict) -> None:
    web["votes"] = []
    assert [i["interest"] for i in (await news.search(PLANNED))["items"]] == [None, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("feed", [None, "<rss", "<!DOCTYPE rss [<!ENTITY a 'b'>]><rss/>"])
async def test_no_readable_feed_is_an_error(web: dict, feed: str | None) -> None:
    web["feeds"] = {"openai.com": feed}
    with pytest.raises(HTTPException) as failure:
        await news.search(PLANNED)
    assert failure.value.status_code == 502 and "hn.algolia.com" not in web["hosts"]
