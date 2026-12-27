"""Журнал действий владельца и подсказка к уведомлениям безопасности (T1 §4.1, §4.3, часть D2).

Дуэт, Dot и пульт записывают, что владелец сделал в чужой системе. Письмо биржи с пометкой
`security` (vera_shared.inbox.runtime_rapid.security) получает подсказку «похоже на действие #N», но
ничем не закрывается: уведомление закрывает только владелец кнопкой «Это ожидаемо»
(`mark_expected`). Подсказку даёт только запись ДО письма и только одному письму.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update

from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.db.models_inbox import OwnerActionRow as Row
from vera_shared.timeutil import utc_naive_now

WINDOW = timedelta(minutes=30)
RETRO_SOURCE = "owner_retro"
SOURCES = frozenset({"duet", "dot", "console"})
# Допустимые значения: системы и действия — закрытые наборы, params — поля фиксированного формата.
# Senders of letters about a login that name the device (vera_shared.inbox.runtime_rapid.own_login).
LOGIN_SENDERS = {"notify.cloudflare.com": "cloudflare", "vercel.com": "vercel", "openrouter.ai": "openrouter",
                 "auth.opera.com": "opera", "x.ai": "grok", "mail.instagram.com": "instagram",
                 "mail.threads.net": "threads", "link.com": "link", "tm.openai.com": "openai"}
LOGIN_SYSTEMS = frozenset(LOGIN_SENDERS.values())
SYSTEMS = frozenset({"bybit", "binance", "okx", "google"}) | LOGIN_SYSTEMS
LOGIN = "login_new_device"
# Only Dmitry himself: the Pult button, a Telegram reply, his words of 25.12.2026 about past letters.
# An agent may press the button over MCP ("pult-mcp"), but that teaches nothing.
BY_OWNER = frozenset({"owner", "telegram", "past_letters"})
ADDRESS_KEEP = timedelta(days=30)
ACTIONS = frozenset({"api_settings_changed", "api_key_created", "login_new_device",
                     "password_changed", "two_factor_changed", "withdrawal_whitelist_changed",
                     "app_access_granted"})
_ACCOUNT = re.compile(r"[\w.@+-]{1,255}")
# Токен короче цельного ключа: серия из 12+ букв и цифр (ключ Bybit — 18) не проходит.
_TOKEN = re.compile(r"(?![\w.-]*[A-Za-z0-9]{12})[A-Za-z0-9_.-]{1,16}")
_SUFFIX = re.compile(r"[A-Za-z0-9]{4,8}")
_FORMATS = {"key_suffix": _SUFFIX, "key_label": _TOKEN, "device": _TOKEN, "scope": _TOKEN,
            "setting": _TOKEN, "permissions": _TOKEN, "place": re.compile(r"(?:[^\W\d_]|[ .,'’-]){2,45}")}
MAX_PARAMS = 8
BAD_PARAMS = "params: поле или значение не подходит"


@dataclass(frozen=True)
class OwnerAction:
    id: int
    at: datetime
    system: str
    account: str
    action: str
    params: dict[str, Any]
    source: str
    recorded_by: str | None
    confirmed: bool


class NotSecurityAlert(Exception):
    """«Это ожидаемо» применимо только к уведомлению безопасности, которое ещё показано владельцу."""


def _norm(value: str) -> str:
    return value.strip().lower()


def _ip_ok(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def clean_params(params: dict[str, Any] | None) -> dict[str, Any]:
    """Только известные поля и только своего формата (суффикс 4–8 символов, IP, короткий токен)."""
    params = params or {}
    if not isinstance(params, dict) or len(params) > MAX_PARAMS:
        raise ValueError(BAD_PARAMS)
    for key, value in params.items():
        if not isinstance(value, str) or len(value) > 45:
            raise ValueError(BAD_PARAMS)
        ok = _ip_ok(value) if key == "ip" else key in _FORMATS and _FORMATS[key].fullmatch(value)
        if not ok:
            raise ValueError(BAD_PARAMS)  # имя поля и значение не повторяем: это ответ вызывающему
    return dict(params)


def clean_identity(system: str, account: str, action: str) -> tuple[str, str, str]:
    system, account, action = _norm(system), _norm(account), _norm(action)
    if system not in SYSTEMS or action not in ACTIONS or not _ACCOUNT.fullmatch(account):
        raise ValueError("система, действие или аккаунт вне допустимого набора")
    return system, account, action


def _action(row: Row) -> OwnerAction:
    return OwnerAction(row.id, row.at, row.system, row.account, row.action,
                       dict(row.params or {}), row.source, row.recorded_by, row.confirmed)


async def record(*, system: str, account: str, action: str, params: dict[str, Any] | None = None,
                 source: str, recorded_by: str | None = None, at: datetime | None = None,
                 confirmed: bool = True) -> OwnerAction:
    """Записать действие владельца. `at` — UTC без пояса; по умолчанию сейчас."""
    if source not in SOURCES:
        raise ValueError("источник записи вне допустимого набора")
    system, account, action = clean_identity(system, account, action)
    row = Row(at=at or utc_naive_now(), system=system, account=account, action=action,
              params=clean_params(params), source=source, recorded_by=recorded_by,
              confirmed=confirmed)
    async with get_session() as s:
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return _action(row)


async def hint_for(*, event_id: int, system: str, account: str, action: str,
                   params: dict[str, Any] | None, received_at: datetime) -> int | None:
    """Запись журнала, на которую похоже письмо; закрепляется за этим письмом и больше ни за каким.

    Подходит только подтверждённая запись людей/пульта (не «Это ожидаемо» задним числом) строго
    ДО письма и не раньше окна WINDOW. Повтор для того же письма возвращает ту же запись.
    """
    try:
        system, account, action = clean_identity(system, account, action)
        wanted = clean_params(params)
    except ValueError:
        return None  # то, что нельзя записать в журнал, ему и не соответствует
    free = or_(Row.used_event_id.is_(None), Row.used_event_id == event_id)
    stmt = (select(Row)
            .where(Row.system == system, Row.account == account, Row.action == action,
                   Row.confirmed.is_(True), Row.source.in_(SOURCES), free,
                   Row.at <= received_at, Row.at >= received_at - WINDOW)
            .order_by(Row.at.desc(), Row.id.desc()))
    async with get_session() as s:
        for row in await s.scalars(stmt):
            if dict(row.params or {}) != wanted:
                continue
            taken = await s.execute(update(Row).where(Row.id == row.id, free)
                                    .values(used_event_id=event_id))
            await s.commit()
            if taken.rowcount:
                return row.id
        return None


async def mark_expected(source_ref: str, *, recorded_by: str) -> OwnerAction:
    """«Это ожидаемо»: владелец закрывает показанное уведомление безопасности.

    Система, аккаунт и действие берутся из самого письма (`kv_receipt.security`), не из запроса.
    Запись действия и решение — одна транзакция под блокировкой строки. Повтор возвращает уже
    созданное действие; чужое решение не перетирается.
    """
    async with get_session() as s:
        item = await s.scalar(select(Item).where(Item.source_kind == "event",
                                                 Item.source_ref == source_ref).with_for_update())
        if item is None:
            raise LookupError(f"inbox item {source_ref} not found")
        found = (item.kv_receipt or {}).get("security")
        if item.reaction == "expected" and (item.decided_by or "").startswith("owner:") \
                and item.owner_action_id:
            done = await s.get(Row, item.owner_action_id)
            if done is not None:
                if recorded_by in BY_OWNER and done.recorded_by not in BY_OWNER:
                    # An agent closed it first. The owner's own word is what teaches the device.
                    done.recorded_by, item.decided_by = recorded_by, f"owner:{recorded_by}"
                    await s.commit()
                return _action(done)
        if item.kind != "security" or item.reaction != "security_alert" or not isinstance(found, dict):
            raise NotSecurityAlert("это не уведомление безопасности или оно уже закрыто")
        system, account, action = clean_identity(found.get("system", ""), found.get("account", ""),
                                                 found.get("action", ""))
        made = Row(at=item.received_at or item.occurred_at or utc_naive_now(), system=system,
                   account=account, action=action, params=clean_params(found.get("params")),
                   source=RETRO_SOURCE, recorded_by=recorded_by, confirmed=True,
                   used_event_id=int(source_ref))
        s.add(made)
        await s.flush()
        now = utc_naive_now()
        item.reaction, item.status = "expected", "decided"
        item.reason = f"владелец подтвердил: owner_action #{made.id}"
        item.owner_action_id, item.decided_by, item.decided_at = made.id, f"owner:{recorded_by}", now
        item.updated_at = now
        await s.commit()
        await s.refresh(made)
        return _action(made)


async def confirmed_login(system: str, account: str, params: dict[str, Any], at: datetime) -> bool:
    """Has the owner confirmed this very device and place before. An address is reassigned, so it expires."""
    stmt = select(Row.params).where(Row.system == system, Row.account == _norm(account), Row.action == LOGIN,
                                    Row.source == RETRO_SOURCE, Row.recorded_by.in_(BY_OWNER),
                                    Row.confirmed.is_(True), Row.at <= at)
    if "ip" in params:
        stmt = stmt.where(Row.at >= at - ADDRESS_KEEP)
    async with get_session() as s:
        return any(dict(known or {}) == params for known in await s.scalars(stmt))


async def learn_login(event_id: int, *, system: str, account: str, params: dict[str, Any], at: datetime) -> bool:
    """A past letter the owner named his own. False: it is already in the journal."""
    system, account, action = clean_identity(system, account, LOGIN)
    async with get_session() as s:
        if await s.scalar(select(Row.id).where(Row.source == RETRO_SOURCE, Row.used_event_id == event_id).limit(1)):
            return False
        s.add(Row(at=at, system=system, account=account, action=action, params=clean_params(params),
                  source=RETRO_SOURCE, recorded_by="past_letters", confirmed=True, used_event_id=event_id))
        await s.commit()
        return True


async def expected_events(event_ids: list[int], *, by_owner: bool = False) -> set[int]:
    """Письма из списка, закрытые кнопкой «Это ожидаемо» (запись owner_retro в журнале). `by_owner` — им самим."""
    if not event_ids:
        return set()
    async with get_session() as s:
        rows = await s.scalars(select(Row.used_event_id).where(
            Row.source == RETRO_SOURCE, Row.used_event_id.in_(event_ids),
            *([Row.recorded_by.in_(BY_OWNER)] if by_owner else [])))
        return {int(r) for r in rows}


async def recent(limit: int = 50) -> list[OwnerAction]:
    async with get_session() as s:
        rows = await s.scalars(select(Row).order_by(Row.at.desc(), Row.id.desc()).limit(limit))
        return [_action(r) for r in rows]
