"""Public editorial search for the seven days ending at the latest Saturday run."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

import httpx
from fastapi import HTTPException
from zoneinfo import ZoneInfo

Topic = Literal["AI", "LLM", "machine learning"]
ICT = ZoneInfo("Asia/Ho_Chi_Minh")


def edition_end(now: datetime) -> datetime:
    local = now.astimezone(ICT)
    end = local.replace(hour=11, minute=0, second=0, microsecond=0)
    end -= timedelta(days=(end.weekday() - 5) % 7)
    return end if end <= local else end - timedelta(weeks=1)


async def search(topic: Topic) -> list[dict[str, str]]:
    end = edition_end(datetime.now(ICT))
    first = int((end - timedelta(weeks=1)).timestamp())
    last = int(end.timestamp())
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.get("https://hn.algolia.com/api/v1/search_by_date", params={
                "tags": "story", "query": topic, "hitsPerPage": 8,
                "numericFilters": f"created_at_i>={first},created_at_i<{last}",
            })
            response.raise_for_status()
            hits = response.json()["hits"]
            if not isinstance(hits, list):
                raise ValueError
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(502, "Не удалось прочитать публичные новости") from exc
    result = []
    for hit in hits[:8]:
        if not isinstance(hit, dict):
            continue
        ident, title, created = hit.get("objectID"), hit.get("title"), hit.get("created_at_i")
        if (isinstance(ident, str) and ident.isascii() and ident.isdigit()
                and isinstance(title, str) and title.strip()
                and type(created) is int and first <= created < last):
            result.append({"title": title[:240], "url": f"https://news.ycombinator.com/item?id={ident}",
                           "published_at": datetime.fromtimestamp(created, ICT).isoformat()})
    return result
