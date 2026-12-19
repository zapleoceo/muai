"""«Согласования»: правки агентов и факты агента поиска ждут решения владельца."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.journal import proposals
from vera_shared.memory import agent_memory
from vera_shared.redact_view import redact_tree, redact_view

from dashboard.approvals_view import TOOL_RU
from dashboard.console.vera.gate import CLIENT, WRITE, section_router

router = section_router()
SHOWN = 100


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["proposal", "memory"]
    id: int = Field(ge=1, le=2**63 - 1)
    approve: bool


def _proposal(row: Any) -> dict[str, Any]:
    preview = (row.after or {}).get("preview") or {}
    return redact_tree({"id": row.id, "tool": row.tool, "title": TOOL_RU.get(row.tool, row.tool),
                        "client": row.client, "created_at": row.created_at.isoformat(),
                        "reason": (row.args or {}).get("reason"), "target_id": row.target_id,
                        "preview": preview})


@router.get("/approvals")
async def vera_approvals() -> dict[str, Any]:
    return {"proposals": [_proposal(r) for r in await proposals.pending(SHOWN)],
            "memories": [{"id": r.id, "text": redact_view(r.content_text),
                          "occurred_at": r.occurred_at.isoformat()}
                         for r in await agent_memory.pending_agent_memories(SHOWN)]}


@router.post("/approvals/decide", dependencies=WRITE)
async def vera_decide(body: Decision) -> dict[str, Any]:
    try:
        if body.kind == "proposal":
            result = await (proposals.approve(body.id) if body.approve else proposals.reject(body.id))
        elif body.approve:
            result = await agent_memory.confirm_agent_memory(body.id, CLIENT)
        else:
            result = await agent_memory.reject_agent_memory(body.id, CLIENT)
    except (ValueError, LookupError) as error:
        raise HTTPException(409, "Это предложение уже решено или не найдено") from error
    return redact_tree(result)
