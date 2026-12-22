"""Owner console endpoints. Other authenticated agents use the same family repository through MCP."""
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from vera_shared import family

from dashboard.console import actions, session

router = APIRouter(prefix="/console/api/family", dependencies=[Depends(session.require_console)])


@router.get("")
async def family_tree() -> dict[str, list[dict[str, Any]]]:
    return await family.read_tree()


@router.post("/{kind}", dependencies=[Depends(actions.require_same_origin)])
async def family_save(kind: str, request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(422, "Проверьте формат записи.") from None
    try:
        return await family.save(kind, data, actor="owner")
    except family.FamilyError as exc:
        raise HTTPException(exc.status, str(exc)) from None
