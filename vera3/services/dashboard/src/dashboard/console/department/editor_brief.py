"""What the BEER AI editor needs before writing: edition news, the source pages and the state of the edition.

The Hub and the saved post stay the real guards. Here the editor only sees what they know.
"""
from __future__ import annotations

import asyncio
import os
import re
from datetime import datetime
from html import unescape
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from vera_shared.beer_ai import (
    CHANNEL,
    OWNER,
    cadence,
    edition_end,
    edition_span,
    in_posting_window,
    post_key,
)
from vera_shared.db import beer_ai_delivery

from dashboard.console.department import editor_cover, editor_media, public_news
from dashboard.console.studio_team import state as st

Row = dict[str, Any]
TEXT_LIMIT, PAGE_BYTES, HOPS, PAGE_SECONDS = 1500, 3_000_000, 4, 15
# Only publishers from the fixed list. A Hacker News address can lead anywhere, so it is never opened.
_HOSTS = {host for _, hosts in public_news.FEEDS.values() for host in hosts} | {"help.make.com", "github.com"}
_DAILY_HOSTS = {host for _, hosts in public_news.DAILY_FEEDS.values() for host in hosts}
_HIDDEN = re.compile(r"<(script|style|noscript|svg|nav|header|footer|aside|form)\b.*?</\1\s*>|<!--.*?-->", re.I | re.S)
_TITLE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.I | re.S)
_MAIN = re.compile(r"<(?:article|main)\b", re.I)
RULE = ("Повтор исключает сервер: на неделю и адресата есть одна запись и один request_id, другой текст отклоняется. "
        "Адресат, право на отправку и время ещё раз проверяются перед отправкой. Отдельной проверки от тебя не нужно. "
        "already_sent=true или state=unconfirmed значит, что новый выпуск этому адресату не готовят.")
DAILY_RULE = ("Повтор исключает сервер: на выпуск и адресата есть одна запись и один request_id; в канал не более "
              "одной редакции в календарный день ICT. already_sent=true, state=unconfirmed или "
              "daily_channel_occupied=true означают, что новый пост в этот канал не готовят. "
              "Нет достойной подтверждённой новости за последние сутки выпуска — не заказывай обложку и не публикуй.")


class _Unreadable(Exception):
    """The reason is shown to the editor."""


def _plain(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", html)).split())


def _extract(html: str, fragment: str) -> Row:
    title = _TITLE.search(html)
    if fragment:
        anchor = re.search(rf"<[^>]*\bid=[\"']?{re.escape(fragment)}[\"'\s>]", html)
        if anchor is None:
            raise _Unreadable("на странице нет раздела из ссылки")
        body = html[anchor.start():]
    else:
        main = _MAIN.search(html)
        body = html[main.start():] if main else html
    text = _plain(_HIDDEN.sub(" ", body))
    if not text:
        raise _Unreadable("на странице нет текста")
    return {"title": _plain(title.group(1)) if title else "", "text": text[:TEXT_LIMIT]}


async def _html(client: httpx.AsyncClient, url: str) -> str:
    """Redirects are followed by hand: every address must belong to a known publisher."""
    for _ in range(HOPS):
        hosts = _HOSTS | _DAILY_HOSTS if cadence() == "daily" else _HOSTS
        if not public_news._public_https(url) or public_news._host(url) not in hosts:
            raise _Unreadable("адрес ведёт на другой сайт")
        async with client.stream("GET", url) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["location"])
                continue
            if response.status_code != 200:
                raise _Unreadable(f"сайт ответил {response.status_code}")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) >= PAGE_BYTES:
                    break
            return body.decode(response.encoding or "utf-8", "replace")
    raise _Unreadable("слишком много переадресаций")


async def _page(client: httpx.AsyncClient, item: Row) -> Row:
    if item["source"] == "discovery":
        return {"error": "не открывалась: сайт вне списка издателей, подтверди факт официальной публикацией"}
    try:
        async with asyncio.timeout(PAGE_SECONDS):
            return _extract(await _html(client, item["url"]), urlsplit(item["url"]).fragment)
    except _Unreadable as exc:
        return {"error": str(exc)}
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, LookupError, ValueError):
        return {"error": "страница не открылась"}


async def _post(edition: str, target: str) -> Row:
    row = await st.find(editor_media.KIND, post_key(edition, target)) or {}
    setting = "OWNER_TELEGRAM_ID" if target == OWNER else "BEER_AI_CHANNEL_ID"
    return {"target": target, "configured": bool(os.getenv(setting, "").strip()),
            "state": row.get("state", "none"), "already_sent": row.get("state") == "sent",
            **{key: row[key] for key in ("receipt", "error") if row.get(key)}}


async def status(scheduled_at: datetime) -> Row:
    """Delivery of the planned edition as the server has it."""
    period = cadence()
    last = edition_end(scheduled_at, period)
    edition, now = last.date().isoformat(), datetime.fromisoformat(st.clock())
    cover = await st.find(editor_cover.KIND, edition) or {}
    posting_time = edition_end(now, period) == last and in_posting_window(now, period)
    result = {"edition": edition, "window": {"from": (last - edition_span(period)).isoformat(), "to": last.isoformat()},
              "cover": cover.get("state", "none"),
              "posts": [await _post(edition, target) for target in (CHANNEL, OWNER)],
              "posting_time": posting_time, "rule": RULE}
    if period == "daily":
        occupied = await beer_ai_delivery.occupied(edition, now)
        result.update(cadence=period, daily_channel_occupied=occupied,
                      posting_time=posting_time and not occupied, rule=DAILY_RULE)
    return result


async def search(scheduled_at: datetime) -> Row:
    found = await public_news.search(scheduled_at)
    async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
        pages = await asyncio.gather(*(_page(client, item) for item in found["items"]))
    items = [{**item, "page": page} for item, page in zip(found["items"], pages, strict=True)]
    return {**found, "items": items, "delivery": await status(scheduled_at)}
