"""Откат правок журнала (`/api/journal/undo`).

Только владелец, только со страницы дашборда (`csrf.same_origin_or_403`). Логика —
в `vera_shared.journal.undo`, та же, что
у MCP; здесь лишь разбор запроса и перевод ошибок в HTTP.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from vera_shared.db.engine import get_session
from vera_shared.graph.edit import GraphEditError
from vera_shared.journal.audit import AuditNotFound
from vera_shared.journal.undo import UndoRefused, undo_entry

from dashboard.csrf import owner_post_gate as _gate

router = APIRouter()
CLIENT = "dashboard"
EntityId = Annotated[int, Field(ge=1)]


class UndoRequest(BaseModel):
    audit_ids: Annotated[list[EntityId], Field(min_length=1, max_length=20)]


@router.post("/api/journal/undo", response_class=JSONResponse)
async def undo_edits(request: Request, body: UndoRequest):
    if (denied := _gate(request)) is not None:
        return denied
    undone: list[int] = []
    try:
        for audit_id in body.audit_ids:
            async with get_session() as s:
                await undo_entry(s, audit_id, CLIENT, force=False)
            undone.append(audit_id)
    except (UndoRefused, AuditNotFound, GraphEditError) as e:
        return JSONResponse({"error": str(e), "undone": undone}, status_code=409)
    return JSONResponse({"ok": True, "undone": undone})
