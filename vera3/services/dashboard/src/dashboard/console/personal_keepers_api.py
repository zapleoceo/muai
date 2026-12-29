"""Кто ведёт личный контур и через сколько минут сказать о невзятой карточке. Меняет только владелец в Пульте."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import personal_keepers
from vera_shared.office.absence import ABSENT_AFTER
from vera_shared.room.personal import DOT, DOT_ACCOUNTS
from vera_shared.timeutil import utc_naive_now

from dashboard.console import session
from dashboard.console.actions import require_same_origin
from dashboard.console.session_release import owner_only

router = APIRouter(prefix="/console/api/agents/personal-keepers", dependencies=[Depends(session.require_console)])
_OWNER = [Depends(require_same_origin), Depends(owner_only)]
Session = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=personal_keepers.MAX_SESSION)]


class KeepersBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sessions: list[Session] = Field(max_length=personal_keepers.MAX_SESSIONS)


class WaitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    minutes: int = Field(ge=1, le=personal_keepers.MAX_WAIT_MINUTES, strict=True)


async def _shown() -> dict[str, Any]:
    async with get_session() as s:
        chosen, minutes = await personal_keepers.sessions(s), await personal_keepers.wait_minutes(s)
        recent = await s.scalars(select(Instance.client_info["session"].as_string()).where(
            Instance.principal.in_(DOT_ACCOUNTS), Instance.last_seen_at >= utc_naive_now() - ABSENT_AFTER))
        known = sorted({name for name in recent if name and name != DOT}, key=str.casefold)
    return {"sessions": chosen, "minutes": minutes, "known": known}


@router.get("")
async def shown() -> dict[str, Any]:
    return await _shown()


@router.put("", dependencies=_OWNER)
async def save(body: KeepersBody) -> dict[str, Any]:
    await personal_keepers.save_sessions(body.sessions)
    return await _shown()


@router.put("/wait", dependencies=_OWNER)
async def set_wait(body: WaitBody) -> dict[str, Any]:
    await personal_keepers.set_wait_minutes(body.minutes)
    return await _shown()
