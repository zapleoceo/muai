"""Дежурные компьютеров в Пульте: кто назначен, на связи ли он и сколько сессий у компьютера."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from vera_shared.db.engine import get_session
from vera_shared.office import machine_leads
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.timeutil import utc_naive_now

from dashboard.console import session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/agents/machine-leads", dependencies=[Depends(session.require_console)])


def _owner_only() -> None:
    if VIA_MCP.get():
        raise HTTPException(403, "В Пульте дежурство меняет только владелец.")


class LeadBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                              max_length=machine_leads.MAX_SESSION)] | None


class SilenceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    minutes: int = Field(ge=1, le=machine_leads.MAX_SILENT_MINUTES, strict=True)


async def _shown() -> dict[str, Any]:
    now = utc_naive_now()
    async with get_session() as s:
        minutes = await machine_leads.silent_minutes(s)
        found = await machine_leads.candidates(s, now)
        active = await machine_leads.leads(s, now)
        items = []
        for computer, title in machine_leads.TITLES.items():
            lead = active.get(computer)
            items.append({"computer": computer, "title": title, "session": lead.session if lead else None,
                          "silent": not lead, "heard_at": lead.heard.isoformat() if lead else None,
                          "expires_at": lead.until.isoformat() if lead else None,
                          "sessions": sorted({row.session for row in found[computer]}, key=str.casefold)})
    return {"items": items, "silent_minutes": minutes}


@router.get("")
async def shown() -> dict[str, Any]:
    return await _shown()


@router.put("/silence", dependencies=[Depends(require_same_origin), Depends(_owner_only)])
async def set_silence(body: SilenceBody) -> dict[str, Any]:
    await machine_leads.set_silent_minutes(body.minutes)
    return await _shown()


@router.put("/{computer}", dependencies=[Depends(require_same_origin), Depends(_owner_only)])
async def assign(computer: Literal["acer", "asus", "server"], body: LeadBody) -> dict[str, Any]:
    try:
        await machine_leads.assign(computer, body.session)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return await _shown()
