"""Дежурные компьютеров в Пульте: кто назначен, на связи ли он и сколько сессий у компьютера."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from vera_shared.db.engine import get_session
from vera_shared.office import machine_leads, machine_view
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

from dashboard.console import session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/agents/machine-leads", dependencies=[Depends(session.require_console)])


class LeadBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                              max_length=machine_leads.MAX_SESSION)]


class SilenceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    minutes: int = Field(ge=1, le=machine_leads.MAX_SILENT_MINUTES, strict=True)


async def _shown() -> dict[str, Any]:
    now = utc_naive_now()
    async with get_session() as s:
        minutes = await machine_leads.silent_minutes(s)
        items = [{"computer": lead.computer, "title": lead.title, "session": lead.session,
                  "silent": lead.silent(now), "heard_at": lead.heard.isoformat() if lead.heard else None,
                  "sessions": sorted({row["session"] for row in await machine_view.sessions(
                      s, office_room(), lead.computer, now)}, key=str.casefold)}
                 for lead in (await machine_leads.leads(s, now)).values()]
    return {"items": items, "silent_minutes": minutes}


@router.get("")
async def shown() -> dict[str, Any]:
    return await _shown()


@router.put("/silence", dependencies=[Depends(require_same_origin)])
async def set_silence(body: SilenceBody) -> dict[str, Any]:
    await machine_leads.set_silent_minutes(body.minutes)
    return await _shown()


@router.put("/{computer}", dependencies=[Depends(require_same_origin)])
async def assign(computer: Literal["acer", "asus", "server"], body: LeadBody) -> dict[str, Any]:
    await machine_leads.assign(computer, body.session)
    return await _shown()
