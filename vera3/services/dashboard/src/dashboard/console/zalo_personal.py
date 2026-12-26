"""Личный Zalo: вход по QR, состояние приёма и отключение. Отправки здесь нет.

Приёмник `vera3-ingestor-zalo` отвечает через свой сокет. QR видит только тот, кто его запросил:
в сводке коннекторов его нет, в базу и журнал он не попадает.
"""
from __future__ import annotations

import base64
import hashlib
import os
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, StrictBool

from dashboard.console import connector_guard, receiver_socket
from dashboard.console.cf_routes import require_console_origin

KEY, TITLE = "zalo_personal", "Личный Zalo"
router = APIRouter(prefix="/zalo/personal", dependencies=[Depends(require_console_origin)])
_STATES = {"new", "connecting", "pairing", "scanned", "declined", "connected", "replaced",
           "expired", "error", "busy"}
#: Незаконченная привязка видна только в форме, для сводки аккаунт просто не подключён.
_FORM_STATES = {"pairing", "scanned", "declined", "error"}
_QR_LIMIT = 200_000
_PNG = b"\x89PNG\r\n\x1a\n"
_LOGOUT_TIMEOUT = 14  # приёмник ждёт ответа Zalo до 10 с


class Consent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: StrictBool = False


def enabled() -> bool:
    return bool(os.getenv("ZALO_SOCKET"))


async def call(action: str, **body) -> dict:
    return await receiver_socket.ask(os.getenv("ZALO_SOCKET"), action, body, name="Zalo",
                                     timeout=_LOGOUT_TIMEOUT if action == "disconnect" else 2)


def _summary(data: dict) -> dict:
    state = data.get("state")
    if state not in _STATES:
        raise ValueError
    result = {"state": state, "linked": data.get("linked") is True,
              "delivery_error": data.get("delivery_error") is True}
    # rejected: события, которые шлюз окончательно не принял. Они лежат на диске и не повторяются.
    for key in ("pending", "delivered", "rejected"):
        result[key] = max(0, int(data.get(key, 0)))
    for key in ("earliest", "latest"):
        if data.get(key):
            result[key] = datetime.fromisoformat(data[key]).astimezone(UTC).isoformat()
    if state == "connected":
        result["last_seen"] = datetime.now(UTC).isoformat()
    return result


async def rows() -> list[dict]:
    """Строка списка коннекторов. Без настроенного приёмника её нет."""
    if not enabled():
        return []
    row = {"key": KEY, "title": TITLE, "server": True}
    try:
        info = _summary(await call("status"))
    except HTTPException:  # записан в receiver_socket
        return [{**row, "state": "unknown"}]
    except (TypeError, ValueError) as exc:
        connector_guard.report(KEY, exc)
        return [{**row, "state": "unknown"}]
    if not info["linked"] and info["state"] in _FORM_STATES:
        info["state"] = "new"
    return [{**row, **info}]


def _image(raw: object) -> str:
    """PNG от Zalo: браузер рисует его на canvas, адресов и разметки в ответе нет."""
    if not isinstance(raw, str) or len(raw) > _QR_LIMIT or not base64.b64decode(raw, validate=True).startswith(_PNG):
        raise ValueError
    return raw


@router.post("/{action}")
async def pair(action: Literal["start", "poll", "cancel", "revoke"], body: Consent, request: Request,
               response: Response) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    if action in {"start", "revoke"} and not body.confirmed:
        raise HTTPException(400, "Подтвердите действие")
    sid = hashlib.sha256(("zalo-v1:" + request.state.console_sid).encode()).hexdigest()
    data = await call("disconnect" if action == "revoke" else action, session=sid)
    try:
        result = _summary(data)
        if action == "revoke":
            if result["linked"] or result["state"] != "new":
                raise ValueError
            return {**result, "check_phone": data.get("check_phone") is not False}
        result["pairing"] = data.get("pairing") is True
        result["remaining"] = min(120, max(0, int(data.get("remaining", 0))))
        if result["state"] == "pairing" and result["remaining"] and data.get("image"):
            result["image"] = _image(data["image"])
        return result
    except (ValueError, TypeError):
        raise HTTPException(503, "Повторите подключение") from None
