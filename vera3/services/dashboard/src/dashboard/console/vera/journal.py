"""Owner-only history and protected reversal of existing Vera edits."""
from __future__ import annotations

from html import unescape
from typing import Annotated

from fastapi import HTTPException, Path, Query
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.graph.connection_data import entity_cards, relationship_triples
from vera_shared.graph.edit import GraphEditError
from vera_shared.journal.audit import AuditNotFound
from vera_shared.journal.undo import UndoRefused, undo_entry
from vera_shared.redact_view import redact_view

from dashboard.console.vera.gate import CLIENT, WRITE, section_router
from dashboard.journal_view import (
    UNDOABLE_KINDS,
    describe_entry,
    entity_ids,
    relationship_ids,
)

router = section_router()
_PAGE = 80
_MAX = 2**63 - 1


@router.get("/journal")
async def history_page(
    before: Annotated[int | None, Query(gt=0, le=_MAX)] = None,
    audit_id: Annotated[int | None, Query(gt=0, le=_MAX)] = None,
):
    query = select(McpAuditRow)
    if audit_id is not None:
        query = query.where(McpAuditRow.id == audit_id)
    elif before is not None:
        query = query.where(McpAuditRow.id < before)
    async with get_session() as session:
        page = (await session.scalars(query.order_by(McpAuditRow.id.desc()).limit(_PAGE + 1))).all()
    rows = list(page[:_PAGE])
    triples = await relationship_triples(relationship_ids(rows))
    names = {i: card.name for i, card in (await entity_cards(entity_ids(rows, triples))).items()}
    return {"more": len(page) > _PAGE, "items": [{
        "id": str(row.id), "client": redact_view(row.client), "at": row.created_at.isoformat(),
        "description": redact_view(unescape(describe_entry(row, names, triples))),
        "original": str(row.undo_of) if row.undo_of is not None else None,
        "undone": row.status == "undone",
        "can_undo": row.status == "applied" and row.undo_of is None and row.target_kind in UNDOABLE_KINDS,
    } for row in rows]}


@router.post("/journal/{audit_id}/undo", dependencies=WRITE)
async def reverse_edit(audit_id: Annotated[int, Path(gt=0, le=_MAX)]):
    try:
        async with get_session() as session:
            result = await undo_entry(session, audit_id, CLIENT, force=False)
    except AuditNotFound as exc:
        raise HTTPException(404, "Запись не найдена.") from exc
    except (UndoRefused, GraphEditError) as exc:
        raise HTTPException(409, "Откат недоступен. Обновите журнал и проверьте последующие изменения.") from exc
    return {"id": str(result["audit_id"])}
