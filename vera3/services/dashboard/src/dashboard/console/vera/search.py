"""«Спросить Веру»: тот же поиск brain-search, что у старой страницы, ответ — JSON."""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.ingest.event_text import describe, parse_content, snippet_of
from vera_shared.redact_view import redact_view

from dashboard.console.vera.gate import WRITE, section_router
from dashboard.search_view import SOURCES_SHOWN, headline
from dashboard.source_registry import resolve_source

log = logging.getLogger(__name__)
router = section_router()
_LIMIT = 15


class SearchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    q: str = Field(min_length=2, max_length=1000)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=90)


def _number(value: object) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _source_rows(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in results:
        event_id = item.get("event_id")
        if not isinstance(event_id, int) or event_id in seen:
            continue
        seen.add(event_id)
        key = str(item.get("source") or "")
        source = resolve_source(key)
        line = describe(parse_content(item.get("content_preview")))
        rows.append({"event_id": event_id, "source": key, "source_title": source.title,
                     "headline": redact_view(headline(key, line, source.title)),
                     "snippet": redact_view(snippet_of(line.body)),
                     "occurred_at": item.get("occurred_at")})
        if len(rows) >= SOURCES_SHOWN:
            break
    return rows


@router.post("/search", dependencies=WRITE)
async def vera_search(body: SearchBody) -> dict[str, Any]:
    url = os.environ.get("SEARCH_URL", "http://brain-search:8000")
    try:
        async with _client() as c:
            reply = await c.post(f"{url}/search", json={"q": body.q.strip(), "limit": _LIMIT},
                                 headers={"X-Internal-Secret": os.environ.get("INTERNAL_SECRET", "")})
    except httpx.HTTPError as error:
        log.warning("поиск Веры: сервис не отвечает: %s", type(error).__name__)
        raise HTTPException(502, "Поиск недоступен: сервис не отвечает") from error
    if reply.status_code != 200:
        log.warning("поиск Веры: HTTP %s", reply.status_code)
        raise HTTPException(502, f"Поиск вернул ошибку (HTTP {reply.status_code})")
    try:
        data = reply.json()
    except ValueError as error:
        raise HTTPException(502, "Поиск вернул непонятный ответ") from error
    results = data.get("results") if isinstance(data, dict) else None
    results = results if isinstance(results, list) else []
    return {"answer": redact_view(str(data.get("answer") or "")),
            "provider": str(data.get("provider") or ""),
            "cost_usd": _number(data.get("cost_usd")),
            "found": len(results),
            "sources": _source_rows([r for r in results if isinstance(r, dict)])}
