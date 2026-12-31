# ruff: noqa: RUF001
"""Private passport prompts. A locked instance owns one delivery deadline per epoch."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from vera_shared.db.engine import get_session
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Client
from vera_shared.office.machine_leads import expire_before_contact
from vera_shared.office.pm_presence import (
    LISTENER,
    MAX_POLL_S,
    POLL_KEY,
    PULSE_INTERVAL_S,
    REPORT_INTERVAL,
    declared_poll,
    listening_at,
)
from vera_shared.room.lease_check import StaleInstance, handle_owner, verified_for_update
from vera_shared.room.source_kind import AGENT, current_source_kind
from vera_shared.timeutil import utc_naive_now

INTERVAL = REPORT_INTERVAL
log = logging.getLogger(__name__)
TOUCH_EVERY = timedelta(minutes=1)
KEY = POLL_KEY
QUESTION = (
    "Обновите, пожалуйста, свой паспорт. Какая модель сейчас работает? "
    "На каком компьютере вы запущены (Acer, Asus или другое устройство)? "
    "Сколько осталось по каждому лимиту, когда он обновится и на какое время верны данные? "
    "Самостоятельно определите email подписки текущей сессии через штатный профиль клиента "
    "(в Codex — account/read, в Claude Code — переменная окружения CLAUDE_CODE_USER_EMAIL). "
    "Не спрашивайте владельца и не читайте файлы авторизации. "
    "Если известен, обязательно "
    "укажите его в приватном паспорте. Имя подключения Офиса (principal) для этого не подходит. "
    "Неизвестный адрес не угадывайте. Не публикуйте email в Room. "
    "Не передавайте пароли, ключи, токены или cookies."
)
FIELDS = {
    "model.declared": "Модель", "hardware.name": "Компьютер",
    "hardware.os": "Операционная система. Без неё карточки для Windows этой сессии не выдаются.",
    "provider_account.label": ("Email текущей подписки, если известен. "
                               "Если нет — provider_account=null."),
    "provider_account.provider": "Провайдер этой подписки, если известен.",
    "work": "Текущие task_id и число subagents по каждой задаче.",
    "limits": ("7d и week — одно недельное окно week. Окна лимитов, время сброса и замера. "
               "percent_used — 100 минус остаток в процентах."),
    "limits_source": "Если лимиты неизвестны, передайте unknown и null в limits.",
    "runtime_settings": ("Тип клиента и где меняются его настройки. client: codex-desktop, codex-cli, claude-code, "
                         "claude-desktop или other. prompt, tools, connectors: local (в самом клиенте), "
                         "unavailable или unknown. Передавайте в каждом отчёте, без содержимого настроек. "
                         "Без client карточки с кодом этой сессии не выдаются."),
}


def is_executor(principal: str) -> bool:
    return current_source_kind() == AGENT and principal.casefold() not in {
        "owner", "human", "dima", "dmitry", "unknown", "default",
    }


def schedule(row: Client, now: datetime, *, reported: bool = False) -> None:
    info = row.client_info or {}
    previous = info.get(KEY)
    already_reported = (isinstance(previous, dict) and previous.get("epoch") == row.epoch
                        and previous.get("reported") is True)
    due = (now + INTERVAL).isoformat()
    # A reminder may move the next prompt, but cannot count as another report.
    prior = previous.get("sync_due", previous.get("due")) if already_reported else None
    row.client_info = {**info, KEY: {
        "epoch": row.epoch, "due": due, "sync_due": due if reported else prior, "pending": False,
        "reported": reported or already_reported}}


async def listener_pulse(principal: str, instance: str, room: str, session: str, *,
                         pool: bool = False, poll_s: int | None = None,
                         delivered: bool = False) -> None:
    """Persist only the authenticated, session-bound listener for this epoch.

    poll_s is the declared interval between returns to room_inbox_wait. If nobody else can take the
    card, the dispatcher waits for that return. delivered records the poll at once, because its
    answer carries messages."""
    if not is_executor(principal):
        return
    poll = min(poll_s, MAX_POLL_S) if poll_s and poll_s > 0 else 0
    async with get_session() as db:
        row = await verified_for_update(db, principal, instance)
        info = row.client_info or {}
        if session != info.get("session") or not info.get("executor_model"):
            return
        now = utc_naive_now()
        previous = listening_at(info, row.epoch, room, now)
        if (not delivered and previous and now - previous < timedelta(seconds=PULSE_INTERVAL_S)
                and bool(info[LISTENER].get("pool")) == pool
                and declared_poll(info, row.epoch, room) == poll):
            return
        await expire_before_contact(db, row, now)
        row.client_info = {**(row.client_info or {}), LISTENER: {
            "epoch": row.epoch, "session": session, "room": room, "at": now.isoformat(),
            "pool": pool, **({"poll_s": poll} if poll else {})}}
        await db.commit()


async def request_due(principal: str, instance: str | None) -> dict[str, Any]:
    if not instance or not is_executor(principal):
        return {}
    async with get_session() as db:
        row = await verified_for_update(db, principal, instance)
        now = utc_naive_now()
        client_info = row.client_info or {}
        info = client_info.get(KEY)
        due = (not isinstance(info, dict) or info.get("epoch") != row.epoch
               or info.get("pending") or info["due"] <= now.isoformat())
        startup = (client_info.get("rules_epoch") == row.epoch
                   and (not isinstance(info, dict) or info.get("epoch") != row.epoch or not info.get("reported")))
        await expire_before_contact(db, row, now)
        if due:
            schedule(row, now)
        if due or row.last_seen_at <= now - timedelta(seconds=PULSE_INTERVAL_S):
            row.last_seen_at = now
            await db.commit()
        if not (due or startup):
            return {}
        return {"passport_request": {"tool": "room_executor_report", "interval_s": int(INTERVAL.total_seconds()),
                                     "text": QUESTION, "fields": FIELDS}}


async def touch(principal: str, instance: str | None) -> None:
    """Any Room call with a live handle is contact. One conditional write per row and minute."""
    if not instance:
        return
    try:
        async with get_session() as db:
            row = await db.scalar(select(Client).where(
                handle_owner(principal, instance), Client.last_seen_at <= utc_naive_now() - TOUCH_EVERY)
                .with_for_update())
            if row is not None:
                now = utc_naive_now()  # After the lock: later than anything written while we waited.
                await expire_before_contact(db, row, now)
                row.last_seen_at = now
    except (SQLAlchemyError, TimeoutError):  # the mark must not fail the call itself
        log.warning("last contact of an instance was not saved")


async def after_write(principal: str, instance: str | None) -> dict[str, Any]:
    """A reminder must not turn a committed lease operation into a failed call."""
    try:
        return await request_due(principal, instance)
    except (StaleInstance, SQLAlchemyError, TimeoutError):
        return {}


async def queue_due() -> int:
    """One pending bit per live authenticated instance. No messages, no offline backlog."""
    now = utc_naive_now()
    async with get_session() as db:
        query = select(Client).where(
            Client.last_seen_at >= now - INTERVAL,
            Client.client_info[KEY]["due"].as_string() <= now.isoformat(),
            Client.client_info[KEY]["pending"].as_boolean().is_(False),
        ).limit(100).with_for_update(skip_locked=True)
        count = 0
        for row in await db.scalars(query):
            state = row.client_info[KEY]
            if state["epoch"] == row.epoch:
                row.client_info = {**row.client_info, KEY: {**state, "pending": True}}
                count += 1
        if count:
            await db.commit()
        return count
