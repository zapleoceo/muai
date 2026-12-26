"""Сводка пульта без имён, ключей, текстов ошибок и обращений к внешним сервисам.

Базу сводка читает по очереди, не больше одного сеанса за раз и в пределах общего срока.
Приёмники WhatsApp и личного Zalo опрашиваются параллельно с этим чтением и вне сеанса, каждый
со своим сроком. Сбой источника даёт `unknown` только в его строке и пишется в журнал
(`connector_guard` через `outbound`: с длительностью, одинаковые повторы свёрнуты).
"""
from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from datetime import UTC
from functools import partial
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.telegram_accounts import SLOT, revoke_telegram_slot, telegram_slots

from dashboard.console import connector_guard as guard
from dashboard.console import (
    connectors_repo,
    direct_login,
    listener_devices,
    outbound,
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

router = APIRouter(prefix="/console/api/connectors", dependencies=[Depends(session.require_console)])
router.include_router(zalo.router)
router.include_router(zalo_personal.router)
_MODELS = connectors_repo.MODELS
#: Общий срок всех чтений базы. Пул ждёт соединения до 30 с, а nginx ответа — 120 с.
DATABASE_DEADLINE = 10.0
_UNKNOWN = {"state": "unknown", "active": 0, "usable": 0}


def _ready(key: str) -> bool:
    if key == "gmail":
        return gmail_oauth_configured()
    if key == "telegram":
        return bool(os.getenv("TELEGRAM_API_ID", "").isdigit() and os.getenv("TELEGRAM_API_HASH"))
    return True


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
    return {"state": state, "last_seen": seen}


async def _shared_session(got: dict[str, Any], catalog: list) -> None:
    """Источники каталога одним сеансом. SAVEPOINT: сбой одного не ломает транзакцию остальным."""
    async with get_session() as db:
        async def nested(call: Callable[[], Awaitable[Any]]) -> Any:
            async with db.begin_nested():
                return await call()

        for source in catalog:
            if source.key != "gmail" or "mailboxes" in got:
                state = partial(_catalog_state, db, source.key, got.get("mailboxes"))
                await guard.read(got, source.key, partial(nested, state))
        if got.get("devices") == []:
            stamp = partial(connectors_repo.legacy_listener_stamp, db)
            await guard.read(got, "stamp", partial(nested, stamp), "listener")


async def _read_all(got: dict[str, Any], catalog: list, live_whatsapp: bool) -> None:
    """Чтения по очереди. Помощники других модулей открывают свой сеанс, поэтому идут вне общего."""
    await guard.read(got, "devices", listener_devices.devices, "listener")
    await guard.read(got, "mailboxes", list_gmail_mailboxes, "gmail")
    if not live_whatsapp:
        await guard.read(got, "whatsapp", _stored_whatsapp)
    await guard.read(got, "shared", partial(_shared_session, got, catalog), "database")
    # Последним: отказ в соединении zalo_summary обрабатывает сам, и после него читать нечего.
    await guard.read(got, "zalo", zalo.zalo_summary)


async def _database(catalog: list, live_whatsapp: bool) -> dict[str, Any]:
    """Прочитанное до срока или отказа в соединении. Чего нет в ответе, то `unknown`."""
    got: dict[str, Any] = {}
    started = outbound.now()
    try:
        async with asyncio.timeout(DATABASE_DEADLINE):
            await _read_all(got, catalog, live_whatsapp)
    except Exception as exc:
        guard.report("database", exc, started)
    return got


def _listener_rows(got: dict[str, Any]) -> list[dict]:
    if got.get("devices"):
        return got["devices"]
    if "stamp" in got:
        return [_legacy_listener(got["stamp"])]
    return [{"key": "listener", "title": "Listener", "state": "unknown"}]


@router.get("")
async def connector_list() -> list[dict]:
    catalog = [source for source in CATALOG if source.key in _MODELS]
    live = whatsapp.enabled()
    async with asyncio.TaskGroup() as group:
        live_task = group.create_task(guard.receiver(
            "whatsapp", whatsapp.summary, {"state": "unknown", "server": True})) if live else None
        personal_task = group.create_task(guard.receiver("zalo_personal", zalo_personal.rows, [
            {"key": zalo_personal.KEY, "title": zalo_personal.TITLE, "server": True, "state": "unknown"}]))
        got = await _database(catalog, live)
    rows = [_catalog_row(source, got.get(source.key) or dict(_UNKNOWN)) for source in catalog]
    stored = {"state": "unknown", "last_seen": None}
    wa = {"key": "whatsapp", "title": "WhatsApp",
          **(live_task.result() if live_task else got.get("whatsapp", stored))}
    zalo_row = got.get("zalo") or {"key": "zalo", "title": "Zalo", "state": "unknown", "personal": "unsupported"}
    personal = personal_task.result()
    if personal:
        zalo_row = {**zalo_row, "personal": "separate"}
    return _listener_rows(got) + [*rows, wa, *personal, zalo_row]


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
