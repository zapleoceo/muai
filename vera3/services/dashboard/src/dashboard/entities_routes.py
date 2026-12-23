"""`POST /entities/roster-sync`: молчуны проектных групп → граф. Кнопка — в пульте, «Дубли»."""
from __future__ import annotations

import contextlib

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from dashboard.csrf import same_origin_or_403
from dashboard.render import owner_or_auth_error
from dashboard.roster_sync import RosterSyncUnavailable, start_roster_sync

router = APIRouter()


@router.post("/entities/roster-sync")
async def entities_roster_sync(request: Request):
    if (resp := owner_or_auth_error(request)) is not None:
        return resp
    if (denied := same_origin_or_403(request)) is not None:
        return denied
    with contextlib.suppress(RosterSyncUnavailable):  # причина уже в логе
        await start_roster_sync()
    return RedirectResponse("/entities/duplicates", status_code=303)
