"""«События»: список с фильтрами и окно события; текст маскируется, как на старой странице."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any

from fastapi import HTTPException, Path, Query
from sqlalchemy.exc import SQLAlchemyError

from dashboard.console.vera.gate import section_router
from dashboard.event_text import describe, parse_content, snippet_of
from dashboard.events_service import load_event_card, load_events_page
from dashboard.events_view import (
    PAGE_STEP,
    STATUS_LABEL,
    TRIAGE_STATUS_INFO,
    cursor_of,
    parse_cursor,
)
from dashboard.redaction import redact_event_row
from dashboard.source_registry import resolve_source
from dashboard.stats import get_stats

router = section_router()
_PREVIEW = 240
_ID = Annotated[int, Path(ge=1, le=2**63 - 1)]


def _item(row: Mapping[str, Any]) -> dict[str, Any]:
    row = redact_event_row(row)
    source = resolve_source(row["source"] or "")
    line = describe(parse_content(row["content_text"]), row.get("metadata"))
    status = row["triage_status"]
    return {"id": row["id"], "source": row["source"], "source_title": source.title,
            "who": line.who or source.title, "venue": line.venue,
            "text": snippet_of(line.body, _PREVIEW), "occurred_at": row["occurred_at"].isoformat(),
            "status": status, "status_label": STATUS_LABEL.get(status, "неизвестно"),
            "importance": row["importance"]}


async def _filters() -> dict[str, Any]:
    try:
        sources = (await get_stats())["sources_all"]
    except (SQLAlchemyError, KeyError, OSError):
        sources = []
    return {"sources": [{"key": key, "title": resolve_source(key).title, "count": count}
                        for key, count in sources if key],
            "statuses": [{"key": key, "label": STATUS_LABEL.get(key, key)} for key in TRIAGE_STATUS_INFO]}


def _transcript(extra: object) -> list[dict[str, Any]]:
    if not isinstance(extra, dict) or extra.get("kind") != "voice_transcript":
        return []
    lines = extra.get("utterances")
    return [{"at": float(u.get("at") or 0), "who": str(u.get("speaker") or ("Я" if u.get("stream") == "mic" else "собеседник")),
             "text": str(u.get("text") or "")}
            for u in (lines if isinstance(lines, list) else []) if isinstance(u, dict)]


@router.get("/events")
async def vera_events(limit: Annotated[int, Query(ge=1, le=PAGE_STEP * 4)] = PAGE_STEP,
                      source: Annotated[str | None, Query(max_length=64)] = None,
                      status: Annotated[str | None, Query(max_length=32)] = None,
                      q: Annotated[str, Query(max_length=200)] = "",
                      before: Annotated[str, Query(max_length=64)] = "") -> dict[str, Any]:
    if before and parse_cursor(before) is None:
        raise HTTPException(422, "Неверная позиция списка")
    page = await load_events_page(limit, source or None, status or None, q.strip(), before)
    return {"items": [_item(row) for row in page.rows],
            "next_before": cursor_of(page.rows[-1]) if page.has_more and page.rows else None,
            "timed_out": page.timed_out, **await _filters()}


@router.get("/events/{event_id}")
async def vera_event(event_id: _ID) -> dict[str, Any]:
    card = await load_event_card(event_id)
    if card is None:
        raise HTTPException(404, "Событие не найдено")
    row, people = card
    row = redact_event_row(row)
    parsed = parse_content(row["content_text"])
    source = resolve_source(row["source"] or "")
    return {"id": row["id"], "source": row["source"], "source_title": source.title,
            "account": row["account"], "project": row["project"],
            "occurred_at": row["occurred_at"].isoformat(), "importance": row["importance"],
            "status": row["triage_status"],
            "status_label": STATUS_LABEL.get(row["triage_status"], "неизвестно"),
            "headers": parsed.headers, "body": parsed.body,
            "transcript": _transcript(row["content_extra"]),
            "people": [{"name": name, "entity_id": entity} for name, entity in people.items()]}
