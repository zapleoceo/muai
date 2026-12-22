"""Bounded read of the primary calendar through the personal Google hub."""
from __future__ import annotations

import json
import os
from datetime import timedelta
from typing import Any

import httpx
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from vera_shared.crypto import decrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.hub import google_calendar as cal


class _Window(BaseModel):
    model_config = ConfigDict(extra="forbid")
    time_min: AwareDatetime
    time_max: AwareDatetime
    limit: int = Field(default=10, ge=1, le=20, strict=True)
    page_token: str | None = Field(default=None, min_length=1, max_length=2048)

    @field_validator("time_min", "time_max", mode="before")
    @classmethod
    def _timestamp(cls, value: object) -> str:
        if not isinstance(value, str) or "T" not in value:
            raise ValueError
        return value


async def _refresh_token() -> str:
    async with get_session() as db:
        row = await db.get(ConsoleSecretRow, cal.SECRET_NAME)
        if not row or not row.value_enc or not row.verified_at:
            raise HTTPException(409, "calendar_consent_required")
        grant = json.loads(decrypt(row.value_enc))
    if not isinstance(grant, dict):
        raise ValueError
    email, refresh = grant.get("email"), grant.get("refresh")
    if not isinstance(email, str) or not isinstance(refresh, str) or not refresh:
        raise ValueError
    if not await cal.personal_calendar_account(email):
        raise HTTPException(403, "insufficient_scope")
    return refresh


def _event(item: dict[str, Any]) -> dict[str, Any]:
    event = {k: item[k] for k in ("id", "summary", "location", "status") if isinstance(item.get(k), str)}
    for key in ("start", "end"):
        stamp = item.get(key)
        if isinstance(stamp, dict):
            event[key] = {k: stamp[k] for k in ("date", "dateTime", "timeZone") if isinstance(stamp.get(k), str)}
    return event


async def calendar_events(client: httpx.AsyncClient, body: dict[str, Any]) -> dict[str, Any]:
    try:
        window = _Window.model_validate(body)
        if not timedelta(0) < window.time_max - window.time_min <= timedelta(days=31):
            raise ValueError
    except ValueError:
        raise HTTPException(422, "invalid_calendar_window") from None
    params = {"timeMin": window.time_min.isoformat(), "timeMax": window.time_max.isoformat(),
              "maxResults": str(window.limit), "singleEvents": "true", "orderBy": "startTime",
              "fields": "nextPageToken,items(id,summary,location,status,start,end)"}
    if window.page_token:
        params["pageToken"] = window.page_token
    try:
        token = await client.post(cal.TOKEN_URL, data={
            "grant_type": "refresh_token", "refresh_token": await _refresh_token(),
            "client_id": os.environ.get("GMAIL_CLIENT_ID", ""),
            "client_secret": os.environ.get("GMAIL_CLIENT_SECRET", ""),
        })
        data = token.json() if token.status_code == 200 else None
        if not isinstance(data, dict) or not cal.calendar_scopes_ok(data.get("scope")):
            raise HTTPException(502, "calendar_grant_declined")
        access = data.get("access_token")
        if not isinstance(access, str) or not access:
            raise ValueError
        response = await client.get(cal.EVENTS_URL, params=params, headers={"Authorization": f"Bearer {access}"})
        if response.status_code != 200:
            raise HTTPException(502, f"google_http_{response.status_code}")
        page = response.json()
        if not isinstance(page, dict) or not isinstance(page.get("items", []), list):
            raise ValueError
    except httpx.RequestError:
        raise HTTPException(502, "google_unavailable") from None
    except (InvalidToken, ValueError):
        raise HTTPException(502, "google_declined") from None
    events = [_event(item) for item in page.get("items", [])[:window.limit] if isinstance(item, dict)]
    return {"events": events, "next_page_token": page.get("nextPageToken")}
