"""Сводка пульта без имён, ключей, текстов ошибок и обращений к внешним сервисам."""
from __future__ import annotations

import asyncio
import os
from datetime import UTC

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StrictBool
from sqlalchemy import false, func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_sources import (
    GmailAccountRow,
    InstagramSessionRow,
    SlackAuthRow,
    TelegramSessionRow,
    TrelloBoardRow,
)
from vera_shared.events.visibility import HIDDEN_STATUS

from dashboard.console import direct_login, listener_devices, session, whatsapp, zalo
from dashboard.console.cf_routes import require_console_origin
from dashboard.console.inbox.sources import whatsapp_signal
from dashboard.gmail_oauth_service import gmail_oauth_configured
from dashboard.source_registry import BY_KEY, CATALOG
from dashboard.source_state import can_disconnect, disconnect
from dashboard.stats import drop_detail_cache

router = APIRouter(prefix="/console/api/connectors", dependencies=[Depends(session.require_console)])
router.include_router(zalo.router)
_MODELS = {
    "telegram": TelegramSessionRow, "gmail": GmailAccountRow, "slack": SlackAuthRow,
    "instagram": InstagramSessionRow, "trello": TrelloBoardRow,
}


def _ready(key: str) -> bool:
    if key == "gmail":
        return gmail_oauth_configured()
    if key == "telegram":
        return bool(os.getenv("TELEGRAM_API_ID", "").isdigit() and os.getenv("TELEGRAM_API_HASH"))
    return True


async def _summary(key: str) -> dict:
    model = _MODELS[key]
    # Не читаем сами аккаунты, last_error может содержать персональные данные.
    expired = model.needs_reauth if key == "gmail" else false()
    failed = model.last_error.is_not(None) if key in {"gmail", "slack", "trello"} else false()
    last = model.last_ok_at if key in {"slack", "gmail"} else model.last_polled_at
    async with get_session() as db:
        rows = (await db.execute(select(model.is_active, expired, failed, last))).all()
    seen = max((stamp for *_, stamp in rows if stamp), default=None)
    active = sum(1 for enabled, _, _, _ in rows if enabled)
    usable = sum(1 for enabled, stale, _, _ in rows if enabled and not stale)
    if any(enabled and stale for enabled, stale, _, _ in rows):
        status = "partial" if usable else "expired"
    elif any(error and (enabled or (key == "slack" and not active)) for enabled, _, error, _ in rows):
        status = "error" if usable else "expired"
    elif key == "trello":
        status = "boards" if usable else "manual"
    elif usable:
        status = "connected"
    else:
        status = "inactive" if rows else "new"
    return {"state": status, "active": active, "usable": usable,
            "last_seen": seen.replace(tzinfo=UTC).isoformat() if seen else None}


async def _legacy_listener() -> dict:
    """A queued delivery does not establish that a process is currently online."""
    row = {"key": "listener", "title": "Listener", "state": "unlisted", "trusted": False}
    async with get_session() as db:
        stamp = await db.scalar(select(func.max(EventRow.received_at)).where(
            EventRow.source == "voice", EventRow.category == "conversation",
            EventRow.account == "laptop", EventRow.triage_status != HIDDEN_STATUS))
    if stamp:
        row["last_received"] = stamp.replace(tzinfo=UTC).isoformat()
    return row


async def _catalog_row(source) -> dict:
    key = source.key
    try:
        state = await _summary(key)
    except Exception:
        state = {"state": "unknown", "active": 0, "usable": 0}
    can_start = source.connect_url and _ready(key) and state["state"] != "unknown"
    # при входе только на my.zapleo.com сессию дашборда для формы подключения выдаёт мост пульта
    connect = (direct_login.dashboard_login_url(f"/sources/{key}/connect") if direct_login.login_hosts()
               else f"{session.dashboard_base_url()}/sources/{key}/connect")
    return {
        "key": key, "title": source.title, **state,
        "connect": connect if can_start else None,
        "disconnect": can_disconnect(key) and state["active"] > 0,
    }


async def _whatsapp_row() -> dict:
    if whatsapp.enabled():
        return {"key": "whatsapp", "title": "WhatsApp", **await whatsapp.summary()}
    try:
        state, _, seen = await whatsapp_signal()
    except Exception:
        state, seen = "unknown", None
    return {"key": "whatsapp", "title": "WhatsApp", "state": state, "last_seen": seen}


async def _listener_rows() -> list[dict]:
    try:
        return await listener_devices.devices() or [await _legacy_listener()]
    except Exception:
        return [{"key": "listener", "title": "Listener", "state": "unknown"}]


@router.get("")
async def connector_list() -> list[dict]:
    # Источники независимы: ожидание приёмника WhatsApp (до 2 с) не должно складываться
    # с опросом таблиц остальных.
    catalog = [source for source in CATALOG if source.key in _MODELS]
    *rows, wa, zalo_row, listeners = await asyncio.gather(
        *map(_catalog_row, catalog), _whatsapp_row(), zalo.zalo_summary(), _listener_rows())
    return listeners + [*rows, wa, zalo_row]


class DisconnectConfirmation(BaseModel):
    confirmed: StrictBool
    active: int


@router.post("/{key}/disconnect", dependencies=[Depends(require_console_origin)])
async def connector_disconnect(key: str, body: DisconnectConfirmation) -> dict:
    if key not in BY_KEY or not can_disconnect(key):
        raise HTTPException(404, "Для этого источника отключение в пульте недоступно")
    if not body.confirmed or body.active < 1:
        raise HTTPException(400, "Подтвердите отключение")
    try:
        count = await disconnect(key, expected=body.active)
    except ValueError as exc:
        raise HTTPException(409, "Подключения изменились. Обновите статус и подтвердите снова.") from exc
    drop_detail_cache(key)
    return {"stopped": count}
