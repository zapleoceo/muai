"""POST /v1/location/owntracks — приём точек с устройств владельца.

OwnTracks (HTTP-режим) шлёт JSON `_type=location` с Basic-авторизацией:
логин = device_id, пароль = токен устройства. Токен выдаётся один раз
(`POST /v1/location/devices`, X-Internal-Secret), в базе лежит только sha256.
Сбор по устройству выключен, пока владелец не включит; отзыв одного устройства
другие не затрагивает; повтор точки (device_id, ts) историю не удваивает.

Отдачи наружу нет: чтение точек здесь не реализовано. Карта и история — только
владельцу через пульт, ни бюджет, ни модели, ни другие агенты доступа не имеют.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
from datetime import UTC, datetime
from typing import Any, Protocol

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from gateway.auth import check_internal_secret

router = APIRouter()
KINDS = ("owntracks", "listener", "tracker")


class LocationStore(Protocol):
    async def get_device(self, device_id: str) -> dict[str, Any] | None: ...
    async def create_device(self, device_id: str, kind: str, label: str | None,
                            token_sha256: str) -> bool: ...
    async def add_point(self, device_id: str, ts: datetime, lat: float, lon: float,
                        acc_m: float | None) -> bool: ...
    async def set_enabled(self, device_id: str, enabled: bool) -> bool: ...
    async def revoke(self, device_id: str) -> bool: ...
    async def delete_points(self, device_id: str) -> int: ...
    async def purge_expired(self, now: datetime) -> int: ...


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def parse_basic(authorization: str | None) -> tuple[str, str] | None:
    scheme, _, raw = (authorization or "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        user, sep, pwd = base64.b64decode(raw.strip(), validate=True).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return None
    return (user, pwd) if sep and user and pwd else None


def parse_owntracks(body: dict[str, Any]) -> tuple[datetime, float, float, float | None] | None:
    """None — не точка (lwt, waypoint, transition и т.п.) или неверные координаты."""
    if body.get("_type") != "location":
        return None
    try:
        lat, lon, tst = float(body["lat"]), float(body["lon"]), int(body["tst"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    acc = body.get("acc")
    acc_m = float(acc) if isinstance(acc, (int, float)) and acc >= 0 else None
    return datetime.fromtimestamp(tst, tz=UTC).replace(tzinfo=None), lat, lon, acc_m


async def authenticate(store: LocationStore, authorization: str | None) -> dict[str, Any]:
    creds = parse_basic(authorization)
    if creds is None:
        raise HTTPException(401, "device credentials required",
                            headers={"WWW-Authenticate": 'Basic realm="vera-location"'})
    device = await store.get_device(creds[0])
    # Сравниваем хэш и для неизвестного устройства — без различимого времени ответа.
    expected = (device or {}).get("token_sha256", "0" * 64)
    ok = hmac.compare_digest(hash_token(creds[1]), expected)
    if device is None or not ok or device.get("revoked_at") is not None:
        raise HTTPException(401, "invalid device credentials")
    return device


async def receive_point(store: LocationStore, authorization: str | None,
                        body: dict[str, Any]) -> dict[str, Any]:
    device = await authenticate(store, authorization)
    if not device.get("enabled"):
        raise HTTPException(403, "collection is not enabled for this device")
    point = parse_owntracks(body)
    if point is None:
        return {"stored": False, "reason": "not a location"}
    ts, lat, lon, acc = point
    return {"stored": await store.add_point(device["device_id"], ts, lat, lon, acc)}


class DeviceIn(BaseModel):
    device_id: str = Field(pattern=r"^[a-z0-9_-]{1,64}$")
    kind: str
    label: str | None = Field(default=None, max_length=120)


async def register_device(store: LocationStore, data: DeviceIn) -> dict[str, Any]:
    if data.kind not in KINDS:
        raise HTTPException(422, "unknown device kind")
    token = secrets.token_urlsafe(32)
    if not await store.create_device(data.device_id, data.kind, data.label, hash_token(token)):
        raise HTTPException(409, "device already exists")
    # Токен показывается один раз; устройство создано выключенным.
    return {"device_id": data.device_id, "token": token, "enabled": False}


class EnabledIn(BaseModel):
    enabled: bool


async def owner_action(found: bool) -> dict[str, Any]:
    if not found:
        raise HTTPException(404, "unknown device")
    return {"ok": True}


def _store() -> LocationStore:
    from gateway.locations_repo import SqlLocationStore
    return SqlLocationStore()


@router.post("/v1/location/owntracks")
async def owntracks(body: dict[str, Any], authorization: str | None = Header(default=None)):
    return await receive_point(_store(), authorization, body)


@router.post("/v1/location/devices")
async def create_device(data: DeviceIn, x_internal_secret: str | None = Header(default=None)):
    check_internal_secret(x_internal_secret)
    return await register_device(_store(), data)


@router.post("/v1/location/devices/{device_id}/enabled")
async def set_enabled(device_id: str, data: EnabledIn,
                      x_internal_secret: str | None = Header(default=None)):
    """Владелец включает или выключает сбор по устройству."""
    check_internal_secret(x_internal_secret)
    return await owner_action(await _store().set_enabled(device_id, data.enabled))


@router.post("/v1/location/devices/{device_id}/revoke")
async def revoke_device(device_id: str, x_internal_secret: str | None = Header(default=None)):
    """Отзыв допуска одного устройства; точки остаются до удаления или срока хранения."""
    check_internal_secret(x_internal_secret)
    return await owner_action(await _store().revoke(device_id))


@router.delete("/v1/location/devices/{device_id}/points")
async def delete_points(device_id: str, x_internal_secret: str | None = Header(default=None)):
    """Удаление всей истории одного устройства."""
    check_internal_secret(x_internal_secret)
    return {"deleted": await _store().delete_points(device_id)}


@router.post("/v1/location/purge")
async def purge(x_internal_secret: str | None = Header(default=None)):
    """Очистка точек старше retention_days; вызывается по расписанию."""
    check_internal_secret(x_internal_secret)
    return {"deleted": await _store().purge_expired(datetime.now(UTC).replace(tzinfo=None))}
