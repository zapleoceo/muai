"""Совместимый API принятия решений владельца."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from vera_shared.journal import proposals
from vera_shared.memory import agent_memory

from dashboard.csrf import owner_post_gate

router = APIRouter()
CLIENT = "dashboard"


class Decision(BaseModel):
    kind: Literal["proposal", "memory"]
    id: int = Field(ge=1)
    approve: bool


@router.post("/api/approvals/decide", response_class=JSONResponse)
async def decide(request: Request, body: Decision):
    if (denied := owner_post_gate(request)) is not None:
        return denied
    try:
        if body.kind == "proposal":
            result = await (proposals.approve(body.id) if body.approve
                            else proposals.reject(body.id))
        elif body.approve:
            result = await agent_memory.confirm_agent_memory(body.id, CLIENT)
        else:
            result = await agent_memory.reject_agent_memory(body.id, CLIENT)
    except (ValueError, LookupError) as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    return JSONResponse(result)
