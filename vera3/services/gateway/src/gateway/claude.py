"""Единый вход памяти через Веру: «запомни» и «найди».

`POST /v1/memory/remember` (прежнее имя `/v1/claude/remember` оставлено для
старых клиентов) пишет факт через `vera_shared.memory.remember.remember_fact`:
точный повтор не пишется, похожая запись обновляется, новая добавляется.
`POST /v1/memory/find` — `vera_shared.memory.find.find`: простой запрос идёт
обычным поиском без модели, сложный — ответом модели.

Ответ remember: {ok, event_id, deduped, dedup_reason, audit_id}; вызывающий по нему
понимает, что факт уже был известен или обновлён, и по audit_id может откатить запись.
"""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field
from vera_shared.memory.find import find
from vera_shared.memory.journal import FactJournal
from vera_shared.memory.remember import remember_fact
from vera_shared.search_client import SearchUnavailable

from gateway.auth import check_internal_secret
from gateway.config import get_settings
from gateway.query import redact_search

AUDIT_CLIENT = "gateway"

router = APIRouter()


class RememberRequest(BaseModel):
    text: str = Field(min_length=3, max_length=8000)
    kind: Literal["fact", "decision", "todo", "preference"] = "fact"
    context: str | None = Field(default=None, max_length=2000)
    tags: list[str] = Field(default_factory=list, max_length=10)


class RememberResponse(BaseModel):
    ok: bool
    event_id: int | None
    deduped: bool
    dedup_reason: Literal["exact", "semantic", "updated", None] = None
    similar_event_id: int | None = None
    similarity: float | None = None
    audit_id: int | None = None


class FindRequest(BaseModel):
    q: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=10, ge=1, le=50)
    mode: Literal["auto", "search", "answer"] = "auto"


@router.post("/v1/memory/remember", response_model=RememberResponse)
@router.post("/v1/claude/remember", response_model=RememberResponse)
async def remember(
    body: RememberRequest,
    x_internal_secret: str | None = Header(default=None),
) -> RememberResponse:
    check_internal_secret(x_internal_secret)
    journal = FactJournal(AUDIT_CLIENT, body.model_dump())
    outcome = await remember_fact(body.text, body.kind, body.context, body.tags,
                                  scope=AUDIT_CLIENT, on_written=journal)
    return RememberResponse(
        ok=True, event_id=outcome.event_id, deduped=outcome.deduped,
        dedup_reason=outcome.dedup_reason,
        similar_event_id=outcome.similar_event_id, similarity=outcome.similarity,
        audit_id=journal.audit_id,
    )


@router.post("/v1/memory/find")
async def memory_find(
    body: FindRequest,
    x_internal_secret: str | None = Header(default=None),
) -> dict[str, Any]:
    check_internal_secret(x_internal_secret)
    settings = get_settings()
    try:
        data = await find(settings.search_url, settings.internal_secret,
                          body.q, body.limit, body.mode)
    except SearchUnavailable as e:
        raise HTTPException(e.status, e.detail) from e
    return redact_search(data)
