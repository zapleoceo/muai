"""Private Unix socket to the read-only receiver. No QR in connector summaries."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
from datetime import UTC, datetime
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from dashboard.console import session
from dashboard.console.cf_routes import require_console_origin

router = APIRouter(prefix="/console/api/connectors/whatsapp", dependencies=[
    Depends(session.require_console), Depends(require_console_origin)])
_STATES = {"new", "connected", "connecting", "pairing", "error", "disconnected", "busy",
           "duplicate", "name_taken"}
SLOT = r"^(primary|[a-f0-9]{16})$"


class Pair(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: StrictBool = False
    id: str | None = Field(None, pattern=SLOT)
    name: str | None = Field(None, min_length=1, max_length=40, pattern=r"^[\p{L}\p{M}\p{N} ._-]+$")
    revision: str | None = Field(None, pattern=r"^[a-f0-9]{24}$")


def enabled() -> bool:
    return bool(os.getenv("WA_SOCKET"))


async def call(action: str, **body) -> dict:
    socket = os.getenv("WA_SOCKET")
    if not socket:
        raise HTTPException(503, "Приёмник WhatsApp недоступен")
    timeout = 2
    try:
        async with asyncio.timeout(timeout), httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=socket), timeout=timeout, trust_env=False,
        ) as client:
            response = await client.post(f"http://receiver/{action}", json=body)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError
            return data
    except (httpx.HTTPError, TimeoutError, OSError, ValueError):
        raise HTTPException(503, "Приёмник WhatsApp недоступен") from None


def _summary(data: dict) -> dict:
    state = data.get("state")
    if state not in _STATES:
        raise ValueError
    result = {"state": state, "server": True, "linked": data.get("linked") is True,
              "delivery_error": data.get("delivery_error") is True}
    for key in ("pending", "delivered"):
        result[key] = max(0, int(data.get(key, 0)))
    for key in ("earliest", "latest"):
        if data.get(key):
            result[key] = datetime.fromisoformat(data[key]).astimezone(UTC).isoformat()
    if state == "connected":
        result["last_seen"] = datetime.now(UTC).isoformat()
    return result


def _account(data: dict) -> dict:
    slot, name = data.get("id"), data.get("name")
    if not isinstance(slot, str) or not re.fullmatch(SLOT, slot) or not isinstance(name, str) or not 1 <= len(name) <= 40:
        raise ValueError
    result = {**_summary(data), "id": slot, "name": name}
    revision = data.get("revision")
    if result["linked"] and isinstance(revision, str) and re.fullmatch("[a-f0-9]{24}", revision):
        result["revision"] = revision
    return result


async def summary() -> dict:
    try:
        data = await call("status")
        result = _summary(data)
        if data.get("accounts"):
            result["accounts"] = [_account(row) for row in data["accounts"] if isinstance(row, dict)]
        return result
    except (HTTPException, TypeError, ValueError):
        return {"state": "unknown", "server": True}


@router.post("/{action}")
async def pair(action: Literal["start", "poll", "cancel", "revoke"], body: Pair, request: Request, response: Response) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    if action in {"start", "revoke"} and not body.confirmed:
        raise HTTPException(400, "Подтвердите действие")
    if action == "revoke" and not (body.id and body.revision):
        raise HTTPException(400, "Выберите подключённый аккаунт")
    if body.name is not None and (action != "start" or body.id in {None, "primary"} or not body.name.strip()):
        raise HTTPException(400, "Дайте новому аккаунту имя")
    sid = hashlib.sha256(("wa-v1:" + request.state.console_sid).encode()).hexdigest()
    data = await call("disconnect" if action == "revoke" else action, session=sid,
                      **body.model_dump(exclude={"confirmed"}, exclude_none=True))
    try:
        result = _summary(data)
        if action == "revoke":
            if result["linked"] or result["state"] != "new":
                raise ValueError
            result["check_phone"] = data.get("check_phone") is not False
        if action in {"start", "poll"} and not result["linked"] and result["state"] in {"pairing", "connecting"}:
            result["remaining"] = min(120, max(0, int(data.get("remaining", 0))))
            image = data.get("image")
            if image and result["remaining"] and result["state"] == "pairing":
                size = image["size"]
                if type(size) is not int or not 21 <= size <= 177:
                    raise ValueError
                bits = base64.b64decode(image["pixels"], validate=True)
                if len(bits) != size * size or max(bits) > 1:
                    raise ValueError
                result["image"] = {"size": size, "pixels": image["pixels"]}
        return result
    except (ValueError, TypeError, KeyError):
        raise HTTPException(503, "Повторите подключение") from None


REVOKED = "Аккаунт отключён, вложения недоступны"


class Revoked(Exception):
    """The account that owned the file was disconnected: its media keys are gone."""


async def active(slot: str) -> bool:
    """False only when the receiver reports this account as not linked. Unknown means keep trying."""
    accounts = (await summary()).get("accounts")
    if not accounts:
        return True
    return any(a["id"] == slot and a["linked"] for a in accounts)


async def download(ident: str, account: str, limit: int) -> bytes:
    if not re.fullmatch(r"wa:[a-f0-9]{64}", ident or "") or not re.fullmatch(r"wa:[a-f0-9]{24}", account or ""):
        raise ValueError
    # No base64/JSON expansion in the dashboard's limited memory budget.
    socket = os.getenv("WA_SOCKET")
    if not socket:
        raise ValueError
    payload = {"id": ident, "account": account, "index": 0}
    async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=socket), timeout=48,
                                trust_env=False) as client, client.stream(
        "POST", "http://receiver/media", json=payload,
    ) as response:
        if response.status_code == 410:
            raise Revoked
        response.raise_for_status()
        if response.headers.get("content-type") != "application/octet-stream":
            raise ValueError
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > limit:
                raise ValueError
            data.extend(chunk)
        if not data:
            raise ValueError
        return bytes(data)
