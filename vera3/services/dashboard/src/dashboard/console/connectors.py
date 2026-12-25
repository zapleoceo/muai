"""Сводка пульта без имён, ключей, текстов ошибок и обращений к внешним сервисам.

Базу сводка читает по очереди, не больше одного сеанса за раз. Приёмники WhatsApp и личного
Zalo опрашиваются параллельно с этим чтением и вне сеанса, каждый со своим сроком. Сбой
источника даёт `unknown` только в его строке и пишется в журнал: имя источника, тип ошибки и
код ответа, без текста ошибки, адресов и ключей.
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import UTC
from functools import partial
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.telegram_accounts import SLOT, revoke_telegram_slot, telegram_slots

from dashboard.console import (
    connectors_repo,
    direct_login,
    listener_devices,
    session,
    whatsapp,
    zalo,
    zalo_personal,
)
from dashboard.console.cf_routes import require_console_origin
from dashboard.console.inbox.sources import whatsapp_signal
from dashboard.gmail_oauth_repo import list_gmail_mailboxes
from dashboard.gmail_oauth_service import gmail_oauth_configured
from dashboard.source_registry import BY_KEY, CATALOG
from dashboard.source_state import can_disconnect, disconnect

log = logging.getLogger(__name__)
router = APIRouter(prefix="/console/api/connectors", dependencies=[Depends(session.require_console)])
router.include_router(zalo.router)
router.include_router(zalo_personal.router)
_MODELS = connectors_repo.MODELS
#: Срок приёмника в сводке. Сам сокет ждёт до 2 с, остальное — запас на разбор ответа.
RECEIVER_DEADLINE = 3.0
_FAILED = object()
_UNKNOWN = {"state": "unknown", "active": 0, "usable": 0}


def _ready(key: str) -> bool:
    if key == "gmail":
        return gmail_oauth_configured()
    if key == "telegram":
        return bool(os.getenv("TELEGRAM_API_ID", "").isdigit() and os.getenv("TELEGRAM_API_HASH"))
    return True


def _report(source: str, exc: BaseException) -> None:
    """Текст исключения в журнал не идёт: в нём бывают адрес сокета, почта или ключ."""
    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else getattr(
        exc, "status_code", None)
    log.warning("connector source failed source=%s error=%s status=%s",
                source, type(exc).__name__, status if isinstance(status, int) else "-")


async def _guarded(source: str, call: Callable[[], Awaitable[Any]], fallback: Any) -> Any:
    try:
        return await call()
    except Exception as exc:
        _report(source, exc)
        return fallback


async def _receiver(source: str, call: Callable[[], Awaitable[Any]], fallback: Any) -> Any:
    """Внешний вызов: свой срок, без сеанса базы."""
    async def bounded() -> Any:
        async with asyncio.timeout(RECEIVER_DEADLINE):
            return await call()
    return await _guarded(source, bounded, fallback)


async def _read(db: AsyncSession, source: str, call: Callable[[], Awaitable[Any]], fallback: Any) -> Any:
    """Свой SAVEPOINT: оборванный запрос одного источника не ломает транзакцию остальным."""
    async def nested() -> Any:
        async with db.begin_nested():
            return await call()
    return await _guarded(source, nested, fallback)


def _with_telegram_accounts(state: dict, accounts: list[dict]) -> dict:
    state["accounts"] = accounts
    if accounts:
        state["active"] = sum(a["active"] for a in accounts)
        state["usable"] = sum(a["state"] == "connected" for a in accounts)
        if state["usable"]:
            state["state"] = "partial" if state["usable"] < state["active"] else "connected"
        else:
            state["state"] = next((a["state"] for a in accounts if a["active"]), "inactive")
    return state


async def _catalog_state(db: AsyncSession, key: str, mailboxes: list[dict] | None) -> dict:
    state = await connectors_repo.catalog_summary(db, key)
    if key == "gmail":
        state["mailboxes"] = mailboxes
    if key == "telegram":
        _with_telegram_accounts(state, [slot.public() for slot in await telegram_slots(db)])
    return state


def _catalog_row(source, state: dict) -> dict:
    key = source.key
    can_start = source.connect_url and _ready(key) and state["state"] != "unknown"
    # при входе только на my.zapleo.com сессию дашборда для формы подключения выдаёт мост пульта
    connect = (direct_login.dashboard_login_url(f"/sources/{key}/connect") if direct_login.login_hosts()
               else f"{session.dashboard_base_url()}/sources/{key}/connect")
    return {
        "key": key, "title": source.title, **state,
        "connect": connect if can_start else None,
        "disconnect": key != "telegram" and can_disconnect(key) and state["active"] > 0,
    }


def _legacy_listener(stamp) -> dict:
    """A queued delivery does not establish that a process is currently online."""
    row = {"key": "listener", "title": "Listener", "state": "unlisted", "trusted": False}
    if stamp:
        row["last_received"] = stamp.replace(tzinfo=UTC).isoformat()
    return row


async def _stored_whatsapp() -> dict:
    state, _, seen = await whatsapp_signal()
    return {"key": "whatsapp", "title": "WhatsApp", "state": state, "last_seen": seen}


async def _database(catalog: list, live_whatsapp: bool) -> tuple[list[dict], list[dict], dict | None, dict]:
    """Все чтения базы по очереди, в каждый момент открыт не больше одного сеанса."""
    # Помощники других модулей открывают свой короткий сеанс, поэтому идут до общего, а не внутри.
    devices = await _guarded("listener", listener_devices.devices, None)
    mailboxes = await _guarded("gmail", list_gmail_mailboxes, None)
    zalo_row = await _guarded("zalo", zalo.zalo_summary,
                              {"key": "zalo", "title": "Zalo", "state": "unknown", "personal": "unsupported"})
    stored = None if live_whatsapp else await _guarded(
        "whatsapp", _stored_whatsapp, {"key": "whatsapp", "title": "WhatsApp", "state": "unknown", "last_seen": None})
    states: dict[str, dict | None] = {}
    stamp: Any = _FAILED
    try:
        async with get_session() as db:
            for source in catalog:
                if source.key != "gmail" or mailboxes is not None:
                    states[source.key] = await _read(
                        db, source.key, partial(_catalog_state, db, source.key, mailboxes), None)
            if devices == []:
                stamp = await _read(db, "listener", partial(connectors_repo.legacy_listener_stamp, db), _FAILED)
    except Exception as exc:
        _report("database", exc)
    rows = [_catalog_row(source, states.get(source.key) or dict(_UNKNOWN)) for source in catalog]
    if devices is None or (not devices and stamp is _FAILED):
        listeners = [{"key": "listener", "title": "Listener", "state": "unknown"}]
    else:
        listeners = devices or [_legacy_listener(stamp)]
    return listeners, rows, stored, zalo_row


@router.get("")
async def connector_list() -> list[dict]:
    catalog = [source for source in CATALOG if source.key in _MODELS]
    live = whatsapp.enabled()
    async with asyncio.TaskGroup() as group:
        live_task = group.create_task(_receiver(
            "whatsapp", whatsapp.summary, {"state": "unknown", "server": True})) if live else None
        personal_task = group.create_task(_receiver("zalo_personal", zalo_personal.rows, [
            {"key": zalo_personal.KEY, "title": zalo_personal.TITLE, "server": True, "state": "unknown"}]))
        listeners, rows, wa, zalo_row = await _database(catalog, live)
    if live_task is not None:
        wa = {"key": "whatsapp", "title": "WhatsApp", **live_task.result()}
    personal = personal_task.result()
    if personal:
        zalo_row = {**zalo_row, "personal": "separate"}
    return listeners + [*rows, wa, *personal, zalo_row]


class TelegramDisconnect(BaseModel):
    confirmed: StrictBool
    id: str = Field(pattern=SLOT)
    revision: str = Field(pattern=r"^[a-f0-9]{24}$")


@router.post("/telegram/revoke", dependencies=[Depends(require_console_origin)])
async def telegram_revoke(body: TelegramDisconnect) -> dict:
    if not body.confirmed:
        raise HTTPException(400, "Подтвердите отключение выбранного аккаунта")
    if not await revoke_telegram_slot(body.id, body.revision):
        raise HTTPException(409, "Подключение изменилось. Обновите список")
    return {"stopped": 1}


class DisconnectConfirmation(BaseModel):
    confirmed: StrictBool
    active: int


@router.post("/{key}/disconnect", dependencies=[Depends(require_console_origin)])
async def connector_disconnect(key: str, body: DisconnectConfirmation) -> dict:
    if key == "telegram" or key not in BY_KEY or not can_disconnect(key):
        raise HTTPException(404, "Для этого источника отключение в пульте недоступно")
    if not body.confirmed or body.active < 1:
        raise HTTPException(400, "Подтвердите отключение")
    try:
        count = await disconnect(key, expected=body.active)
    except ValueError as exc:
        raise HTTPException(409, "Подключения изменились. Обновите статус и подтвердите снова.") from exc
    return {"stopped": count}
