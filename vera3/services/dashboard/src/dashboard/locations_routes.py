"""`/locations` — карта-схема и история за сутки, только владельцу."""
from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from dashboard.locations_repo import day_points, device_rows
from dashboard.locations_view import locations_body
from dashboard.render import _render, owner_or_redirect

router = APIRouter()


@router.get("/locations", response_class=HTMLResponse)
async def locations_page(request: Request):
    if (resp := owner_or_redirect(request)) is not None:
        return resp
    now = datetime.now(UTC).replace(tzinfo=None)
    devices = await device_rows()
    tracks = {d["device_id"]: await day_points(d["device_id"], now) for d in devices if not d["revoked"]}
    return HTMLResponse(_render("journal", locations_body(devices, tracks)))
