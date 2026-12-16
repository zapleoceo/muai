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
from pydantic import BaseModel, ConfigDict, StrictBool

from dashboard.console import session
from dashboard.console.cf_routes import require_console_origin

router = APIRouter(prefix="/console/api/connectors/whatsapp", dependencies=[
    Depends(session.require_console), Depends(require_console_origin)])
_STATES = {"new", "connected", "connecting", "pairing", "error", "disconnected", "busy"}


class Pair(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: StrictBool = False


def enabled() -> bool:
    return bool(os.getenv("WA_SOCKET"))


async def call(action: str, **body) -> dict:
    socket = os.getenv("WA_SOCKET")
    if not socket:
        raise HTTPException(503, "Приёмник WhatsApp недоступен")
    timeout = 48 if action == "media" else 2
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


async def summary() -> dict:
    try:
        return _summary(await call("status"))
    except (HTTPException, TypeError, ValueError):
        return {"state": "unknown", "server": True}


@router.post("/{action}")
async def pair(action: Literal["start", "poll", "cancel"], body: Pair, request: Request, response: Response) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    if action == "start" and not body.confirmed:
        raise HTTPException(400, "Подтвердите подключение")
    sid = hashlib.sha256(("wa-v1:" + request.state.console_sid).encode()).hexdigest()
    data = await call(action, session=sid)
    try:
        result = _summary(data)
        if action != "cancel" and not result["linked"] and result["state"] in {"pairing", "connecting"}:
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


async def download(ident: str, account: str) -> str:
    if not re.fullmatch(r"wa:[a-f0-9]{64}", ident or "") or not re.fullmatch(r"wa:[a-f0-9]{24}", account or ""):
        raise ValueError
    try:
        return (await call("media", id=ident, account=account, index=0))["b64"]
    except HTTPException:
        raise ValueError from None
