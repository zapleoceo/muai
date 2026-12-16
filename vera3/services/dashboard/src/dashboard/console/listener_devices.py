"""Owner-approved Listener installations. No access to voice, commands or console sessions."""
from __future__ import annotations

import hashlib
import re
import time
from collections import Counter
from datetime import UTC, datetime
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from dashboard.console import session
from dashboard.console.cf_routes import require_console_origin
from dashboard.console.studio_team import state as st

KIND = "listener_device"
owner = APIRouter(prefix="/console/api/connectors/listener", dependencies=[
    Depends(session.require_console), Depends(require_console_origin)])
signals = APIRouter()


def device_id(code: str) -> str:
    # Separate the approval code from the opaque UI key.
    return hashlib.sha256(("listener-v1:" + code).encode()).hexdigest()[:32]


class Label(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=40)
    model: str = Field(default="", max_length=40)

    @field_validator("name", "model")
    @classmethod
    def safe_label(cls, value: str) -> str:
        if not re.fullmatch(r"[\w .()+-]*", value) or re.search(
                r"(?i)[a-f0-9]{12}|(?:[a-f0-9]{2}-){5}[a-f0-9]{2}", value):
            raise ValueError("Укажите короткое название без идентификаторов")
        return " ".join(value.split())


class Confirmation(BaseModel):
    confirmed: StrictBool


class Approval(Label, Confirmation):
    code: str = Field(pattern=r"^[a-f0-9]{32}$")
    expected: str | None = None


@owner.post("/approve")
async def approve(body: Approval) -> dict:
    if not body.confirmed:
        raise HTTPException(400, "Подтвердите устройство")
    uid = device_id(body.code)
    if body.expected is not None and body.expected != uid:
        raise HTTPException(409, "Код принадлежит другой установке")
    async with st.atomic():
        old = await st.find(KIND, uid)
        if old and old["enabled"]:
            raise HTTPException(409, "Устройство уже добавлено")
        await st.put(KIND, uid, {"name": body.name, "model": body.model, "enabled": True,
                                 "after": max((old or {}).get("after", 0), time.time_ns() // 1_000_000),
                                 "at": datetime.now(UTC).isoformat()})
    return {"id": uid}


@owner.post("/{uid}/rename")
async def rename(uid: str, body: Label) -> dict:
    async with st.atomic():
        row = await st.require(KIND, uid)
        await st.put(KIND, uid, {**row, "name": body.name, "model": body.model})
    return {"id": uid}


@owner.post("/{uid}/disable")
async def disable(uid: str, body: Confirmation) -> dict:
    if not body.confirmed:
        raise HTTPException(400, "Подтвердите отключение устройства")
    async with st.atomic():
        row = await st.require(KIND, uid)
        await st.put(KIND, uid, {**row, "enabled": False})
    return {"id": uid}


class Signal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    public: str = Field(pattern="^[0-9a-f]{64}$")
    signature: str = Field(pattern="^[0-9a-f]{128}$")
    sent: int
    system: Literal["Windows", "Linux", "Darwin"]
    release: str = Field(pattern=r"^[0-9.]{1,24}$")
    client: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$", max_length=20)

    def verify(self) -> str:
        if abs(time.time_ns() // 1_000_000 - self.sent) > 120_000:
            raise InvalidSignature
        public = bytes.fromhex(self.public)
        message = f"vera-listener/v1|{self.sent}|{self.system}|{self.release}|{self.client}"
        Ed25519PublicKey.from_public_bytes(public).verify(
            bytes.fromhex(self.signature), message.encode("ascii"))
        return device_id(hashlib.sha256(public).hexdigest()[:32])


@signals.post("/console/listener/signal", status_code=204)
async def signal(request: Request) -> None:
    """Only the signed client may refresh its own, previously approved entry."""
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 1024:
            raise HTTPException(413)
        raw.extend(chunk)
    try:
        body = Signal.model_validate_json(raw)
        uid = body.verify()
    except (InvalidSignature, ValueError):
        raise HTTPException(403, "Сигнал отклонён") from None
    if not await st.find(KIND, uid):
        raise HTTPException(403, "Сигнал отклонён")
    async with st.atomic():
        row = await st.require(KIND, uid)
        if not row["enabled"] or body.sent <= row["after"]:
            raise HTTPException(403, "Сигнал отклонён")
        await st.put(KIND, uid, {**row, "after": body.sent, "seen": st.clock(),
                                 "os": f"{body.system} {body.release}", "client": body.client})


async def _unpaired(rows: list[dict]) -> list[dict]:
    """A gateway timestamp is not a device. Never identify a laptop from this signal."""
    presence = await st.find("connector", "listener")
    if not presence or not presence.get("seen"):
        return []
    seen = datetime.fromisoformat(presence["seen"])
    lag = (datetime.now(UTC) - seen).total_seconds()
    if lag < 0:
        return []
    # On approval hide a previous anonymous heartbeat immediately. A subsequent
    # unsigned client can coexist with the individually verified installations.
    if rows and (lag > 300 or any(datetime.fromisoformat(row["at"]) >= seen for row in rows)):
        return []
    return [{"key": "listener", "title": "Listener", "trusted": False,
             "state": "online" if lag <= 300 else "silent", "last_seen": seen.isoformat()}]


async def devices() -> list[dict]:
    rows = await st.rows(KIND)
    names = Counter(row["name"].casefold() for row in rows)
    short = Counter(row["id"][:8] for row in rows)
    result = []
    for row in rows:
        uid, name, seen = row["id"], row["name"], row.get("seen")
        title = f"Listener · {name}"
        if names[name.casefold()] > 1:
            title += " · " + (uid[:8] if short[uid[:8]] == 1 else uid)
        state = "unverified"
        if not row["enabled"]:
            state = "inactive"
        elif seen:
            lag = (datetime.now(UTC) - datetime.fromisoformat(seen)).total_seconds()
            state = "connected" if 0 <= lag <= 300 else "stale"
        result.append({"key": "listener", "id": uid, "title": title, "name": name,
                       "model": row["model"], "os": row.get("os"), "client": row.get("client"),
                       "last_seen": seen, "state": state, "trusted": bool(row["enabled"] and seen)})
    try:
        return result + await _unpaired(rows)
    except Exception:
        if not result:
            raise
        return result
