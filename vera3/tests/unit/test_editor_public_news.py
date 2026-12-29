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
    assert set(found["unavailable"]) == (set(news.FEEDS) | {"n8n", "Make"}) - {"OpenAI"}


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


@pytest.mark.asyncio
async def test_public_discovery_and_make_dates_are_distinct_from_verified_publisher_dates(web: dict) -> None:
    reports = [
        {"objectID": "20", "title": "AI adoption in regional companies",
         "url": "https://www.reuters.com/technology/ai-adoption/", "created_at": "2026-12-24T09:05:00Z",
         "points": 34, "num_comments": 7},
        {"objectID": "21", "title": "AI adoption in regional companies",
         "url": "https://reuters.com/technology/ai-adoption/?source=hn", "created_at": "2026-12-24T09:15:00Z",
         "points": 20, "num_comments": 4},
        {"objectID": "22", "title": "AI headline without a date", "url": "https://example.com/no-date",
         "points": 99, "num_comments": 9},
    ]
    web["votes"].extend(reports)
    web["feeds"]["help.make.com"] = (
        ":::LinkArrayItem\n@December 22, 2026@\n"
        "[New automation tools](https://help.make.com/new-tools)&#x20;\n\nNew triggers.\n:::\n"
        ":::LinkArrayItem\n@December 26, 2026@\n"
        "[No known time](https://help.make.com/time)\n\nUnknown publication time.\n:::\n"
    ).replace("@", chr(96))

    found = await news.search(PLANNED)
    reuters, = (row for row in found["items"] if row["publisher"] == "Reuters")
    make, = (row for row in found["items"] if row["publisher"] == "Make")
    assert reuters["source"] == "discovery" and reuters["date_precision"] == "discussion"
    assert reuters["interest"]["points"] == 34 and reuters["summary"]
    assert make["source"] == "publisher" and make["date_precision"] == "day"
    assert make["interest"] is None and make["topic"] == "automation"
    assert all(row["title"] != reports[-1]["title"] for row in found["items"])
    assert web["hosts"].count("hn.algolia.com") == 4


@pytest.mark.asyncio
async def test_matching_public_coverage_keeps_the_primary_source(web: dict) -> None:
    article = item("Launch", "https://arstechnica.com/ai/launch/", "Thu, 24 Dec 2026 11:00:00 GMT")
    web["feeds"]["arstechnica.com"] = f"<rss><channel>{article}</channel></rss>"

    launch, = (row for row in (await news.search(PLANNED))["items"] if row["title"] == "Launch")
    assert launch["source"] == "publisher" and launch["publisher"] == "OpenAI"
    assert launch["related_reporting"] == [
        {"publisher": "Ars Technica", "url": "https://arstechnica.com/ai/launch/"},
    ]


@pytest.mark.asyncio
async def test_release_anchors_on_one_changelog_are_distinct(web: dict) -> None:
    version_one = item("Claude Code 2.1.357", "https://code.claude.com/docs/en/changelog#2-1-357",
                       "Tue, 22 Dec 2026 11:00:00 GMT")
    version_two = item("Claude Code 2.1.358", "https://code.claude.com/docs/en/changelog#2-1-358",
                       "Wed, 23 Dec 2026 11:00:00 GMT")
    web["feeds"]["code.claude.com"] = f"<rss><channel>{version_one}{version_two}</channel></rss>"
    web["votes"].append({"objectID": "9", "points": 50, "num_comments": 8,
                         "url": "https://code.claude.com/docs/en/changelog?utm_source=hn#2-1-357"})

    found = await news.search(PLANNED)
    releases = {row["title"]: row["interest"] for row in found["items"] if row["publisher"] == "Anthropic Claude Code"}
    assert releases == {
        "Claude Code 2.1.357": {"points": 50, "comments": 8, "url": "https://news.ycombinator.com/item?id=9"},
        "Claude Code 2.1.358": None,
    }
