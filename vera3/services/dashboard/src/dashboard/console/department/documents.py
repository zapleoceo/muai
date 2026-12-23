"""Owner-editable documents and revisioned model context for the department."""
from __future__ import annotations

from hashlib import sha256
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from vera_shared.redact_view import redact_tree

from dashboard.console import actions, session
from dashboard.console.department import document_repo
from dashboard.console.department.document_repo import KIND
from dashboard.console.studio_team import state as st

router = APIRouter(prefix="/console/api/department", dependencies=[Depends(session.require_console)])
DocumentID = Annotated[str, StringConstraints(pattern=r"^[\w-][\w.-]{0,127}$")]


class Edit(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    rev: int = Field(ge=0, description="Текущая версия документа или 0 при создании")
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    text: str


def _public(row: st.Row) -> st.Row:
    return {key: row[key] for key in ("id", "title", "text", "rev", "at")}


@router.get("/documents")
async def documents() -> list[st.Row]:
    return [_public(row) for row in await st.rows(KIND)]


@router.get("/documents/{id}/history")
async def history(id: DocumentID) -> list[st.Row]:
    rows = await document_repo.revisions(id)
    if not rows:
        raise HTTPException(404, "Документ не найден")
    return [_public(row) for row in rows]


@router.post("/documents/{id}", dependencies=[Depends(actions.require_same_origin)])
async def save(id: DocumentID, body: Edit) -> st.Row:
    return await write(id, body)


async def write(key: str, body: Edit, request_id: str | None = None) -> st.Row:
    """A retried tool call can replay the last result without incrementing rev."""
    digest = sha256(request_id.encode()).hexdigest() if request_id else None
    async with st.atomic():
        old = await st.find(KIND, key)
        if old and digest and old.get("digest") == digest:
            if (old["rev"], old["title"], old["text"]) != (body.rev + 1, body.title, body.text):
                raise HTTPException(409, "Запрос уже выполнен с другими данными")
            return _public(old)
        data = body.model_dump()
        if digest:
            data["digest"] = digest
        row = await st.edit(KIND, key, body.rev, data)
        if old:
            await document_repo.archive(_public(old))
        return _public(row)


async def context(ids: list[str]) -> list[st.Row]:
    """Only selected documents, in prompt order. A missing reference must be visible."""
    if not ids:
        return []
    async with st.atomic():
        rows = [_public(await st.require(KIND, key)) for key in dict.fromkeys(ids)]
    return redact_tree(rows)
