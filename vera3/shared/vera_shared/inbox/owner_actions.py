"""Журнал действий владельца и сверка уведомлений безопасности (T1 §4.1, §4.3, часть D2).

Пишут Дуэт, Dot и пульт. Уведомление безопасности от известного отправителя сверяется
с журналом: точное совпадение система + аккаунт + действие + параметры в окне 30 минут →
`expected`; иначе `security_alert` (показать владельцу сразу). Оба исхода остаются в
`inbox_items` (реакция, `owner_action_id`, причина).
"""

from __future__ import annotations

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


def _norm(value: str) -> str:
    return value.strip().lower()


def _action(row: Row) -> OwnerAction:
    return OwnerAction(row.id, row.at, row.system, row.account, row.action,
                       dict(row.params or {}), row.source, row.recorded_by, row.confirmed)


async def record(*, system: str, account: str, action: str, params: dict[str, Any] | None = None,
                 source: str, recorded_by: str | None = None, at: datetime | None = None,
                 confirmed: bool = True) -> OwnerAction:
    """Записать действие владельца. `at` — UTC без пояса; по умолчанию сейчас."""
    row = Row(at=at or utc_naive_now(), system=_norm(system), account=_norm(account),
              action=_norm(action), params=params or {}, source=source,
              recorded_by=recorded_by, confirmed=confirmed)
    async with get_session() as s:
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return _action(row)


async def find_match(*, system: str, account: str, action: str, params: dict[str, Any] | None,
                     at: datetime) -> OwnerAction | None:
    """Ближайшее по времени подтверждённое действие с теми же системой, аккаунтом, типом и параметрами."""
    stmt = (select(Row)
            .where(Row.system == _norm(system), Row.account == _norm(account),
                   Row.action == _norm(action), Row.confirmed.is_(True),
                   Row.at >= at - WINDOW, Row.at <= at + WINDOW))
    async with get_session() as s:
        rows = [r for r in await s.scalars(stmt) if dict(r.params or {}) == (params or {})]
    rows.sort(key=lambda r: abs(r.at - at))
    return _action(rows[0]) if rows else None


async def reconcile(item_id: int, *, system: str, account: str, action: str,
                    params: dict[str, Any] | None = None) -> Reconciled:
    """Закрыть уведомление безопасности по журналу: expected при совпадении, иначе security_alert."""
    async with get_session() as s:
        item = await s.get(Item, item_id, with_for_update=True)
        if item is None:
            raise LookupError(f"inbox item {item_id} not found")
        at = item.received_at or item.occurred_at or utc_naive_now()
    match = await find_match(system=system, account=account, action=action, params=params, at=at)
    reaction = "expected" if match else "security_alert"
    reason = (f"owner_action #{match.id}: {match.system}/{match.account} {match.action} в {match.at:%H:%M:%S}"
              if match else f"в журнале нет действия {system}/{account} {action} за 30 мин")
    await _decide(item_id, reaction, reason, match.id if match else None)
    return Reconciled(reaction, match.id if match else None)


async def mark_expected(item_id: int, *, system: str, account: str, action: str,
                        params: dict[str, Any] | None = None, recorded_by: str) -> OwnerAction:
    """«Это ожидаемо»: владелец задним числом подтверждает уведомление — записать действие и закрыть."""
    async with get_session() as s:
        item = await s.get(Item, item_id)
        if item is None:
            raise LookupError(f"inbox item {item_id} not found")
        at = item.received_at or item.occurred_at or utc_naive_now()
    made = await record(system=system, account=account, action=action, params=params,
                        source=RETRO_SOURCE, recorded_by=recorded_by, at=at)
    await _decide(item_id, "expected", f"владелец подтвердил: owner_action #{made.id}", made.id,
                  decided_by=f"owner:{recorded_by}")
    return made


async def _decide(item_id: int, reaction: str, reason: str, owner_action_id: int | None,
                  decided_by: str = RULE) -> None:
    now = utc_naive_now()
    async with get_session() as s:
        row = await s.get(Item, item_id, with_for_update=True)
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
        await s.commit()


async def recent(limit: int = 50) -> list[OwnerAction]:
    async with get_session() as s:
        rows = await s.scalars(select(Row).order_by(Row.at.desc(), Row.id.desc()).limit(limit))
        return [_action(r) for r in rows]
