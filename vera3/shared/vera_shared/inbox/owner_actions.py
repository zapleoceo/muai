"""Журнал действий владельца и сверка уведомлений безопасности (T1 §4.1, §4.3, часть D2).

Пишут Дуэт, Dot и пульт. Уведомление безопасности от известного отправителя сверяется
с журналом: точное совпадение система + аккаунт + действие + параметры в окне 30 минут →
`expected`; иначе `security_alert` (показать владельцу сразу). Оба исхода остаются в
`inbox_items` (реакция, `owner_action_id`, причина).
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.db.models_inbox import OwnerActionRow as Row
from vera_shared.timeutil import utc_naive_now

WINDOW = timedelta(minutes=30)
RULE = "rule:owner_actions"
RETRO_SOURCE = "owner_retro"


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


@dataclass(frozen=True)
class Reconciled:
    reaction: str  # expected | security_alert
    owner_action_id: int | None
    reason: str = ""

    @property
    def show_owner(self) -> bool:
        """Несовпадение: владельцу показать сразу (реакция security_alert в ленте Входящих)."""
        return self.reaction == "security_alert"


class NotSecurityAlert(Exception):
    """«Это ожидаемо» применимо только к уведомлению безопасности, которое ещё показано владельцу."""


# Допустимые значения: системы и действия — закрытые наборы, params — поля фиксированного формата.
SYSTEMS = frozenset({"bybit", "binance", "okx", "github", "google"})
ACTIONS = frozenset({"api_settings_changed", "api_key_created", "login_new_device",
                     "password_changed", "two_factor_changed", "withdrawal_whitelist_changed"})
_ACCOUNT = re.compile(r"[\w.@+-]{1,255}")
_TOKEN = re.compile(r"[A-Za-z0-9_.-]{1,24}")  # короче цельного ключа (обычно 32+ символа)
_SUFFIX = re.compile(r"[A-Za-z0-9]{4,8}")
_FORMATS = {"key_suffix": _SUFFIX, "key_label": _TOKEN, "device": _TOKEN, "scope": _TOKEN,
            "setting": _TOKEN, "permissions": _TOKEN}
MAX_PARAMS = 8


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
        raise ValueError("params: нужен объект до 8 полей")
    for key, value in params.items():
        if not isinstance(value, str) or len(value) > 45:
            raise ValueError(f"params: значение {key!r} не подходит")
        ok = _ip_ok(value) if key == "ip" else key in _FORMATS and _FORMATS[key].fullmatch(value)
        if not ok:
            raise ValueError(f"params: поле {key!r} не разрешено или значение не того формата")
    return dict(params)


def clean_identity(system: str, account: str, action: str) -> tuple[str, str, str]:
    system, account, action = _norm(system), _norm(account), _norm(action)
    if system not in SYSTEMS or action not in ACTIONS or not _ACCOUNT.fullmatch(account):
        raise ValueError("система, действие или аккаунт вне допустимого набора")
    return system, account, action


def _norm(value: str) -> str:
    return value.strip().lower()


def _action(row: Row) -> OwnerAction:
    return OwnerAction(row.id, row.at, row.system, row.account, row.action,
                       dict(row.params or {}), row.source, row.recorded_by, row.confirmed)


def _row(system: str, account: str, action: str, params: dict[str, Any] | None, source: str,
         recorded_by: str | None, at: datetime | None, confirmed: bool = True) -> Row:
    system, account, action = clean_identity(system, account, action)
    return Row(at=at or utc_naive_now(), system=system, account=account, action=action,
               params=clean_params(params), source=source, recorded_by=recorded_by, confirmed=confirmed)


async def record(*, system: str, account: str, action: str, params: dict[str, Any] | None = None,
                 source: str, recorded_by: str | None = None, at: datetime | None = None,
                 confirmed: bool = True) -> OwnerAction:
    """Записать действие владельца. `at` — UTC без пояса; по умолчанию сейчас."""
    row = _row(system, account, action, params, source, recorded_by, at, confirmed)
    async with get_session() as s:
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return _action(row)


async def find_match(*, system: str, account: str, action: str, params: dict[str, Any] | None,
                     at: datetime) -> OwnerAction | None:
    """Ближайшее по времени подтверждённое действие с теми же системой, аккаунтом, типом и параметрами."""
    try:
        wanted = clean_params(params)
    except ValueError:
        return None  # то, что нельзя записать в журнал, ему и не соответствует
    stmt = (select(Row)
            .where(Row.system == _norm(system), Row.account == _norm(account),
                   Row.action == _norm(action), Row.confirmed.is_(True),
                   Row.at >= at - WINDOW, Row.at <= at + WINDOW))
    async with get_session() as s:
        rows = [r for r in await s.scalars(stmt) if dict(r.params or {}) == wanted]
    rows.sort(key=lambda r: abs(r.at - at))
    return _action(rows[0]) if rows else None


async def classify(*, system: str, account: str, action: str, params: dict[str, Any] | None,
                   at: datetime) -> Reconciled:
    """Исход сверки без записи в базу Входящих: им пользуются живой маршрут и reconcile."""
    match = await find_match(system=system, account=account, action=action, params=params, at=at)
    if match:
        reason = f"owner_action #{match.id}: {match.system} {match.action} в {match.at:%H:%M:%S}"
        return Reconciled("expected", match.id, reason)
    return Reconciled("security_alert", None, f"в журнале нет действия {system} {action} за 30 мин")


def _owner_decided(item: Item) -> bool:
    return (item.decided_by or "").startswith("owner:")


async def reconcile(item_id: int, *, system: str, account: str, action: str,
                    params: dict[str, Any] | None = None) -> Reconciled:
    """Закрыть уведомление безопасности по журналу: expected при совпадении, иначе security_alert."""
    async with get_session() as s:
        item = await s.get(Item, item_id)
        if item is None:
            raise LookupError(f"inbox item {item_id} not found")
        if _owner_decided(item):  # решение владельца не перетираем
            return Reconciled(item.reaction or "expected", item.owner_action_id)
        at = item.received_at or item.occurred_at or utc_naive_now()
    verdict = await classify(system=system, account=account, action=action, params=params, at=at)
    reaction, reason, match_id = verdict.reaction, verdict.reason, verdict.owner_action_id
    async with get_session() as s:
        row = await s.get(Item, item_id, with_for_update=True)
        if _owner_decided(row):
            return Reconciled(row.reaction or "expected", row.owner_action_id)
        _decide(row, reaction, reason, match_id, RULE)
        await s.commit()
    return verdict


async def mark_expected(item_id: int, *, system: str, account: str, action: str,
                        params: dict[str, Any] | None = None, recorded_by: str) -> OwnerAction:
    """«Это ожидаемо»: только для показанного владельцу уведомления безопасности.

    Запись действия и решение — одна транзакция под блокировкой строки. Повтор возвращает
    уже созданное действие и ничего не добавляет; чужое решение не перетирается.
    """
    row_values = _row(system, account, action, params, RETRO_SOURCE, recorded_by, None)
    async with get_session() as s:
        item = await s.get(Item, item_id, with_for_update=True)
        if item is None:
            raise LookupError(f"inbox item {item_id} not found")
        if item.kind != "security":
            raise NotSecurityAlert("это не уведомление безопасности")
        if item.reaction == "expected" and _owner_decided(item) and item.owner_action_id:
            done = await s.get(Row, item.owner_action_id)
            if done is not None:
                return _action(done)
        if item.reaction != "security_alert" or item.status != "decided":
            raise NotSecurityAlert("уведомление уже закрыто или ещё не разобрано")
        row_values.at = item.received_at or item.occurred_at or utc_naive_now()
        s.add(row_values)
        await s.flush()
        _decide(item, "expected", f"владелец подтвердил: owner_action #{row_values.id}",
                row_values.id, f"owner:{recorded_by}")
        await s.commit()
        await s.refresh(row_values)
        return _action(row_values)


def _decide(row: Item, reaction: str, reason: str, owner_action_id: int | None, decided_by: str) -> None:
    now = utc_naive_now()
    row.kind = "security"
    row.reaction = reaction
    row.status = "decided"
    row.reason = reason
    row.owner_action_id = owner_action_id
    row.decided_at = now
    row.decided_by = decided_by
    if row.received_at:
        row.decision_ms = max(0, int((now - row.received_at).total_seconds() * 1000))
    row.updated_at = now


async def recent(limit: int = 50) -> list[OwnerAction]:
    async with get_session() as s:
        rows = await s.scalars(select(Row).order_by(Row.at.desc(), Row.id.desc()).limit(limit))
        return [_action(r) for r in rows]
