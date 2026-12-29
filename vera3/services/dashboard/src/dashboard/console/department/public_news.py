"""News of the week from the publishers' own feeds, with independent interest from Hacker News."""
from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx
from fastapi import HTTPException
from zoneinfo import ZoneInfo

Row = dict[str, Any]
ICT = ZoneInfo("Asia/Ho_Chi_Minh")
WEEK = timedelta(weeks=1)
LIMIT = 15
# Publisher -> (its official feed, the host of its own articles).
FEEDS = {
    "OpenAI": ("https://openai.com/news/rss.xml", "openai.com"),
    "Google": ("https://blog.google/technology/ai/rss/", "blog.google"),
    "Google DeepMind": ("https://deepmind.google/blog/rss.xml", "deepmind.google"),
    "Mistral": ("https://mistral.ai/rss.xml", "mistral.ai"),
    "Hugging Face": ("https://huggingface.co/blog/feed.xml", "huggingface.co"),
}
_HN = "https://hn.algolia.com/api/v1/search_by_date"
_FAILURES = (httpx.HTTPError, ElementTree.ParseError, ValueError, KeyError, TypeError)


def edition_end(moment: datetime) -> datetime:
    """The latest Saturday 11:00 ICT at `moment`, the planned time of the edition."""
    local = moment.astimezone(ICT)
    end = local.replace(hour=11, minute=0, second=0, microsecond=0)
    end -= timedelta(days=(end.weekday() - 5) % 7)
    return end if end <= local else end - WEEK


def edition_of(moment: datetime) -> str:
    return edition_end(moment).date().isoformat()


def _address(url: str) -> str:
    parts = urlsplit(url)
    return f"{(parts.hostname or '').removeprefix('www.')}{parts.path.rstrip('/')}"


def _articles(body: bytes, publisher: str, first: datetime, last: datetime) -> list[Row]:
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        raise ValueError("a feed has no document type")
    found = []
    for item in ElementTree.fromstring(body).iter("item"):
        title, url = (item.findtext("title") or "").strip(), (item.findtext("link") or "").strip()
        published = parsedate_to_datetime(item.findtext("pubDate") or "")
        if published.tzinfo is None:
            published = published.replace(tzinfo=UTC)
        parts = urlsplit(url)
        if (title and first <= published < last and parts.scheme == "https"
                and (parts.hostname or "").removeprefix("www.") == FEEDS[publisher][1]):
            summary = re.sub(r"<[^>]*>", " ", item.findtext("description") or "")
            found.append({"title": title[:240], "url": url, "publisher": publisher,
                          "published_at": published.astimezone(ICT).isoformat(),
                          "summary": " ".join(summary.split())[:400]})
    return found


async def _interest(client: httpx.AsyncClient, host: str, first: datetime) -> dict[str, Row]:
    """Readers' votes for the articles of one publisher, by article address."""
    response = await client.get(_HN, params={
        "tags": "story", "query": host, "restrictSearchableAttributes": "url", "hitsPerPage": 100,
        "numericFilters": f"created_at_i>={int(first.timestamp())}"})
    response.raise_for_status()
    best: dict[str, Row] = {}
    for hit in response.json()["hits"]:
        key, points = _address(hit.get("url") or ""), int(hit.get("points") or 0)
        if key not in best or points > best[key]["points"]:
            best[key] = {"points": points, "comments": int(hit.get("num_comments") or 0),
                         "url": f"https://news.ycombinator.com/item?id={int(hit['objectID'])}"}
    return best


async def _publisher(client: httpx.AsyncClient, name: str, first: datetime, last: datetime) -> list[Row] | None:
    """Articles of one publisher, None when its feed cannot be read. Unknown interest stays None."""
    feed, host = FEEDS[name]
    try:
        response = await client.get(feed)
        response.raise_for_status()
        articles = _articles(response.content, name, first, last)
    except _FAILURES:
        return None
    try:
        votes = await _interest(client, host, first) if articles else {}
    except _FAILURES:
        votes = {}
    return [{**article, "interest": votes.get(_address(article["url"]))} for article in articles]


async def search(scheduled_at: datetime) -> Row:
    """Articles of the seven days before the planned edition, the most discussed first."""
    last = edition_end(scheduled_at)
    first = last - WEEK
    async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=True) as client:
        found = await asyncio.gather(*(_publisher(client, name, first, last) for name in FEEDS))
    if all(articles is None for articles in found):
        raise HTTPException(502, "Не удалось прочитать публичные новости")
    items = [article for articles in found for article in articles or ()]
    items.sort(key=lambda a: (a["interest"] or {}).get("points", -1), reverse=True)
    return {"edition": last.date().isoformat(), "items": items[:LIMIT],
            "unavailable": [name for name, articles in zip(FEEDS, found, strict=True) if articles is None]}
