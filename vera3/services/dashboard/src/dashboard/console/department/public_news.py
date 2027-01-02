"""Public candidates in the configured edition window; discussion and publication dates are separate."""
from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from html import unescape
from itertools import zip_longest
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx
from fastapi import HTTPException
from vera_shared.beer_ai import ICT, cadence, edition_end, edition_span

from dashboard.console.department.public_releases import releases

Row = dict[str, Any]
LIMIT = 26
# Publisher -> (official feed, allowed article hosts).
FEEDS = {
    "OpenAI": ("https://openai.com/news/rss.xml", ("openai.com",)),
    "Google": ("https://blog.google/technology/ai/rss/", ("blog.google",)),
    "Google DeepMind": ("https://deepmind.google/blog/rss.xml", ("deepmind.google",)),
    "Google Safety": ("https://blog.google/innovation-and-ai/technology/safety-security/rss/", ("blog.google",)),
    "Mistral": ("https://mistral.ai/rss.xml", ("mistral.ai",)),
    "Hugging Face": ("https://huggingface.co/blog/feed.xml", ("huggingface.co",)),
    "Anthropic Claude": ("https://claude.com/changelog/rss.xml", ("claude.com",)),
    "Anthropic Claude Code": ("https://code.claude.com/docs/en/changelog/rss.xml", ("code.claude.com",)),
    "Microsoft AI": ("https://azure.microsoft.com/en-us/blog/category/ai-machine-learning/feed/",
                     ("azure.microsoft.com",)),
    "GitHub": ("https://blog.github.com/changelog/feed/", ("github.blog", "blog.github.com")),
    "Zapier": ("https://zapier.com/blog/feeds/latest/", ("zapier.com",)),
    "Ars Technica": ("https://arstechnica.com/ai/feed/", ("arstechnica.com",)),
    "MIT Technology Review": ("https://www.technologyreview.com/topic/artificial-intelligence/feed/",
                              ("technologyreview.com",)),
    "Wired": ("https://www.wired.com/feed/tag/ai/latest/rss", ("wired.com",)),
}
# Only feeds whose public HTTPS response and dated RSS metadata were verified.
# Broad editorial sources require an explicit AI signal; no article/paywall scraping.
DAILY_FEEDS = {
    "MacRumors": ("https://feeds.macrumors.com/MacRumors-Front", ("macrumors.com",)),
    "Neowin": ("https://www.neowin.net/news/rss/", ("neowin.net",)),
    "Apple Developer": ("https://developer.apple.com/news/rss/", ("developer.apple.com",)),
    "Tom's Hardware": ("https://www.tomshardware.com/feeds.xml", ("tomshardware.com",)),
}
_REPORTERS = frozenset({"Ars Technica", "MIT Technology Review", "Wired", "MacRumors", "Neowin", "Tom's Hardware"})
_AI_RELEVANT = re.compile(
    r"\b(?:AI|artificial intelligence|machine learning|LLMs?|GPT[\w.-]*|OpenAI|Claude|Gemini|"
    r"DeepMind|Copilot|Mistral|Llama|agentic|AI agents?|xAI|Hugging Face|Apple Intelligence)\b", re.I,
)
_SOCIAL = frozenset({"news.ycombinator.com", "reddit.com", "x.com", "twitter.com", "mobile.twitter.com", "t.co", "mobile.x.com"})
_HN = "https://hn.algolia.com/api/v1/search_by_date"
_HN_QUERIES = (("AI", None), ("LLM", None), ("automation", None), ("reuters.com", "url"))
_FAILURES = (httpx.HTTPError, ElementTree.ParseError, ValueError, KeyError, TypeError)
_ATOM = "{http://www.w3.org/2005/Atom}"
_TOPICS = (
    ("safety", re.compile(r"\b(?:safety|security|incident|breach|exfiltration|privacy|governance)\b", re.I)),
    ("automation", re.compile(r"\b(?:automat\w*|workflows?|no.code|zapier|n8n|integrations?)\b", re.I)),
    ("models", re.compile(r"\b(?:models?|llms?|gpt[\w.-]*|gemini|claude|mistral|llama|inference)\b", re.I)),
    ("tools", re.compile(r"\b(?:AI|agents?|copilot|developer|devtools|coding|releases?)\b", re.I)),
)
_MAKE_NOTE = re.compile(
    r"^:::LinkArrayItem\s*\n\x60([^\n\x60]+)\x60\s*\n\[([^\]\n]+)\]\((https://help\.make\.com/[^)\s]+)\)"
    r"(?:&#x20;)?[ \t]*\n(.*?)(?=^:::)", re.M | re.S,
)


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def _public_https(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return (parts.scheme == "https" and bool(parts.hostname) and parts.username is None
                and parts.password is None and parts.port in (None, 443))
    except ValueError:
        return False


def _address(url: str) -> str:
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    fragment = f"#{parts.fragment}" if path.rsplit("/", 1)[-1] == "changelog" and parts.fragment else ""
    return f"{_host(url)}{path}{fragment}"


def _timestamp(value: str, *, strict: bool = False) -> datetime | None:
    if not value:
        return None
    try:
        published = datetime.fromisoformat(value)
    except ValueError:
        try:
            published = parsedate_to_datetime(value)
        except ValueError:
            return None
    return published if published.tzinfo else None if strict else published.replace(tzinfo=UTC)


def _topic(title: str, summary: str) -> str | None:
    for text in (title, summary):
        for name, pattern in _TOPICS:
            if pattern.search(text):
                return name
    return None


def _article(title: str, url: str, publisher: str, published: datetime | None, summary: str, *,
             topic: str, source: str = "publisher", date_precision: str = "time",
             discussion: datetime | None = None) -> Row:
    clean = " ".join(unescape(re.sub(r"<[^>]*>", " ", summary)).split())
    return {"title": title.strip(), "url": url, "publisher": publisher,
            "published_at": published.astimezone(ICT).isoformat() if published else None,
            "discussion_at": discussion.astimezone(ICT).isoformat() if discussion else None, "date_precision": date_precision,
            "summary": clean, "topic": topic, "source": source}


def _articles(body: bytes, publisher: str, first: datetime, last: datetime) -> list[Row]:
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        raise ValueError("a feed has no document type")
    root = ElementTree.fromstring(body)
    found = []
    for entry in (*root.iter("item"), *root.iter(f"{_ATOM}entry")):
        if entry.tag == "item":
            title, url = entry.findtext("title", ""), entry.findtext("link", "").strip()
            date, summary = entry.findtext("pubDate", ""), entry.findtext("description", "")
        else:
            links = (node.get("href", "") for node in entry.findall(f"{_ATOM}link")
                     if node.get("rel", "alternate") == "alternate")
            url, title = next(links, "").strip(), entry.findtext(f"{_ATOM}title", "")
            date, summary = entry.findtext(f"{_ATOM}published", ""), entry.findtext(f"{_ATOM}summary", "")
        published = _timestamp(date, strict=cadence() == "daily")
        hosts = (FEEDS | DAILY_FEEDS)[publisher][1]
        if not (title.strip() and published and first <= published < last
                and _public_https(url) and _host(url) in hosts):
            continue
        if publisher in DAILY_FEEDS and not _AI_RELEVANT.search(title + " " + summary):
            continue
        topic = _topic(title, summary)
        if topic is None and publisher in {"Zapier", "GitHub", "Google Safety"}:
            continue
        source = "reporting" if publisher in _REPORTERS else "publisher"
        found.append(_article(title, url, publisher, published, summary, topic=topic or "tools", source=source))
    return found


async def _publisher(client: httpx.AsyncClient, name: str, first: datetime, last: datetime) -> list[Row] | None:
    try:
        response = await client.get((FEEDS | DAILY_FEEDS)[name][0])
        response.raise_for_status()
        return _articles(response.content, name, first, last)
    except _FAILURES:
        return None


async def _n8n(first: datetime, last: datetime) -> list[Row] | None:
    try:
        entries = await releases("n8n-io/n8n", 8, stable_only=True)
    except HTTPException:
        return None
    found = []
    for row in entries:
        published = _timestamp(row["published_at"], strict=cadence() == "daily")
        if published and first <= published < last and re.fullmatch(r"n8n@\d+\.\d+\.\d+", row["tag"]):
            found.append(_article(row["title"], row["url"], "n8n", published, row["summary"], topic="automation"))
    return found


async def _make(client: httpx.AsyncClient, first: datetime, last: datetime) -> list[Row] | None:
    found = []
    available = False
    for year in sorted({first.year, last.year}, reverse=True):
        try:
            response = await client.get(f"https://help.make.com/{year}.md")
            response.raise_for_status()
        except httpx.HTTPError:
            continue
        available = True
        for date, title, url, summary in _MAKE_NOTE.findall(response.text):
            try:
                published = datetime.strptime(date, "%B %d, %Y").replace(tzinfo=ICT)
            except ValueError:
                continue
            # The site gives a date, so do not assert membership for a partially covered day.
            if first <= published and published + timedelta(days=1) <= last:
                found.append(_article(title, url, "Make", published, summary,
                                      topic="automation", date_precision="day"))
    return found if available else None


async def _stories(client: httpx.AsyncClient, query: str, attribute: str | None,
                   first: datetime, last: datetime) -> list[Row]:
    params = {"tags": "story", "query": query, "hitsPerPage": 60,
              "numericFilters": f"created_at_i>={int(first.timestamp())},created_at_i<{int(last.timestamp())}"}
    if attribute:
        params["restrictSearchableAttributes"] = attribute
    try:
        response = await client.get(_HN, params=params)
        response.raise_for_status()
        hits = response.json()["hits"]
        return [hit for hit in hits if isinstance(hit, dict)] if isinstance(hits, list) else []
    except _FAILURES:
        return []


def _discovery(hits: list[Row], official: list[Row], first: datetime, last: datetime,
               feeds: dict | None = None) -> list[Row]:
    by_address = {_address(row["url"]): row for row in official}
    domains = {host for _, hosts in (feeds or FEEDS).values() for host in hosts} | {"help.make.com"}
    candidates = []
    for hit in hits:
        try:
            url = hit.get("url") or ""
            if not _public_https(url):
                continue
            host = _host(url)
            points, comments = hit.get("points"), hit.get("num_comments")
            if not isinstance(points, int) or not isinstance(comments, int):
                continue
            interest = {"points": points, "comments": comments,
                        "url": f"https://news.ycombinator.com/item?id={int(hit['objectID'])}"}
            address = _address(url)
            if row := by_address.get(address):
                if row["interest"] is None or (points, comments) > (
                    row["interest"]["points"], row["interest"]["comments"],
                ):
                    row["interest"] = interest
                    if discussed := _timestamp(hit.get("created_at") or "", strict=True):
                        row["discussion_at"] = discussed.astimezone(ICT).isoformat()
                continue
            title = hit.get("title") or ""
            discussed = _timestamp(hit.get("created_at") or "", strict=True)
            topic = _topic(title, "")
            if (host in domains or host in _SOCIAL
                    or not (topic and discussed and first <= discussed < last)
                    or points < 8 or comments == 0):
                continue
            publisher = "Reuters" if host == "reuters.com" else host
            summary = hit.get("story_text") or title
            row = _article(title, url, publisher, None, summary, topic=topic,
                           source="discovery", date_precision="discussion", discussion=discussed)
            row["interest"] = interest
            candidates.append(row)
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return candidates


def _ranked(items: list[Row]) -> list[Row]:
    groups: dict[str, list[Row]] = defaultdict(list)
    seen_urls: set[str] = set()
    by_title: dict[str, Row] = {}
    for row in sorted(items, key=lambda a: (
        a["source"] == "publisher", (a["interest"] or {}).get("comments", -1),
        (a["interest"] or {}).get("points", -1), a["published_at"] or a.get("discussion_at") or "",
    ), reverse=True):
        url = _address(row["url"])
        title = re.sub(r"\W+", " ", row["title"].casefold()).strip()
        if url in seen_urls:
            continue
        seen_urls.add(url)
        if preferred := by_title.get(title):
            if row["source"] == "reporting" and _host(row["url"]) != _host(preferred["url"]):
                preferred.setdefault("related_reporting", []).append(
                    {"publisher": row["publisher"], "url": row["url"]},
                )
            continue
        by_title[title] = row
        groups[row["topic"]].append(row)
    diverse = [row for group in zip_longest(*groups.values()) for row in group if row is not None]
    preferred, overflow = [], []
    counts: dict[str, int] = defaultdict(int)
    for row in diverse:
        counts[row["publisher"]] += 1
        (preferred if counts[row["publisher"]] <= 4 else overflow).append(row)
    return (preferred + overflow)[:LIMIT]


async def search(scheduled_at: datetime) -> Row:
    """Candidates in the 24h daily or legacy seven-day window before the planned 11:00 ICT slot."""
    period = cadence()
    last = edition_end(scheduled_at, period)
    first = last - edition_span(period)
    feeds = FEEDS | DAILY_FEEDS if period == "daily" else FEEDS
    names = (*feeds, "n8n", "Make")
    async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=True) as client:
        found = await asyncio.gather(
            *(_publisher(client, name, first, last) for name in feeds), _n8n(first, last), _make(client, first, last),
        )
        if all(articles is None for articles in found):
            raise HTTPException(502, "Не удалось прочитать публичные новости")
        matches = await asyncio.gather(*(_stories(client, q, a, first, last) for q, a in _HN_QUERIES))
    official = [{**row, "interest": None} for articles in found for row in articles or ()]
    discovery = _discovery([hit for hits in matches for hit in hits], official, first, last, feeds)
    items = _ranked(official + discovery)
    return {"edition": last.date().isoformat(), "cadence": period, "window_start": first.isoformat(),
            "window_end": last.isoformat(), "items": items, "no_news": not items,
            "unavailable": [name for name, articles in zip(names, found, strict=True) if articles is None]}
