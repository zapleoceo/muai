"""Vera memory for department agents: search and the full text of one visible event."""
from __future__ import annotations

import os
from datetime import date

from fastapi import HTTPException
from pydantic import Field, field_validator
from vera_shared.events import queries
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.redact_view import redact_view
from vera_shared.search_client import SearchUnavailable, search_brain
from vera_shared.text_limits import MAX_TEXT_CHARS

from dashboard.console.studio_team import state as st
from dashboard.console.studio_team.plans import Form

PAGE_CHARS = 8_000
_FOUND = ("event_id", "source", "occurred_at", "content_preview")


class Search(Form):
    query: str = Field(min_length=2, max_length=MAX_TEXT_CHARS)
    limit: int = Field(default=10, ge=1, le=30)
    source: str | None = Field(default=None, max_length=64, description="Например telegram, gmail, voice")
    start: str | None = Field(default=None, description="С даты, ГГГГ-ММ-ДД")
    end: str | None = Field(default=None, description="До даты, не включая её, ГГГГ-ММ-ДД")

    @field_validator("start", "end")
    @classmethod
    def check_date(cls, value: str | None) -> str | None:
        return None if value is None else date.fromisoformat(value).isoformat()


class Event(Form):
    event_id: int = Field(ge=1, le=2**63 - 1)
    offset: int = Field(default=0, ge=0, description="Начало следующей части из next_offset")


async def search(query: str, limit: int, **filters: str | None) -> list[st.Row]:
    try:
        data = await search_brain(
            os.environ.get("SEARCH_URL", "http://brain-search:8000"), os.environ.get("INTERNAL_SECRET", ""),
            query, limit, retrieve_only=True, filters={k: v for k, v in filters.items() if v})
    except SearchUnavailable as error:
        raise HTTPException(502, "Поиск по памяти сейчас недоступен") from error
    return [{key: row.get(key) for key in _FOUND} for row in (data.get("results") or [])[:limit]]


async def event(event_id: int, offset: int) -> st.Row:
    row = await queries.get_event_row(event_id)
    if row is None or row.triage_status == HIDDEN_STATUS:
        raise HTTPException(404, "Событие не найдено")
    # Mask the whole text first: a secret must not survive on a page boundary.
    text = redact_view("\n\n".join(part for part in (row.content_text, row.transcript_text) if part))
    end = offset + PAGE_CHARS
    return {"event_id": row.id, "source": row.source, "project": row.project,
            "occurred_at": row.occurred_at.isoformat() + "Z", "text": text[offset:end],
            "next_offset": end if end < len(text) else None}
