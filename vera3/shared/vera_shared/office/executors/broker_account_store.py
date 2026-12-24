"""Последний ответ брокера об учётке серверного исполнителя — для процессов без клиента брокера.

Ёмкость брокера читает только бот, а карточки выдаёт и сервер MCP. Поэтому бот кладёт ответ в
служебное поле `_broker_account` записи экземпляра (`room_lease_instances.client_info`): клиент его
записать не может, новая регистрация начинает без него. Адреса почты и тариф сюда не пишутся,
отпечаток — короткий HMAC брокера, подписку он не раскрывает."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.executors.broker_port import (
    BrokerAbsentWindow,
    BrokerAccount,
    BrokerQuotaWindow,
)
from vera_shared.office.executors.broker_quota import CAPACITY_FRESH, CLOCK_SKEW, Login
from vera_shared.office.pm_presence import is_archived
from vera_shared.room.lease_instances import verified_for_update

#: есть в `_SERVER_KEYS` (lease_instances.py)
ACCOUNT_KEY = "_broker_account"


@dataclass(frozen=True)
class StoredAccount:
    """Подходит расчёту как есть: протокол `QuotaUser` из broker_quota.py."""
    principal: str
    instance_id: str
    login: Login
    #: None — брокер учётку не назвал, запись не разобрана или ответ старше CAPACITY_FRESH
    last_account: BrokerAccount | None
    #: время ответа брокера; времена замеров — в окнах last_account
    capacity_at: datetime | None
    #: время замера → когда он пришёл впервые: повтор того же замера его не обновляет
    received: Mapping[str, datetime] = field(default_factory=dict)


async def save_broker_account(principal: str, instance: str, login: Login,
                              account: BrokerAccount | None, answered_at: datetime) -> None:
    async with get_session() as s:
        row = await verified_for_update(s, principal, instance)
        info, windows = row.client_info or {}, (account.quota_windows or ()) if account is not None else ()
        before = _received(info.get(ACCOUNT_KEY), row.epoch, login)
        row.client_info = {**info, ACCOUNT_KEY: {
            "epoch": row.epoch, "login": list(login), "answered_at": answered_at.isoformat(),
            "received": {w.measured_at: before.get(w.measured_at, answered_at).isoformat() for w in windows},
            "account": asdict(replace(account, plan=None)) if account is not None else None}}
        await s.commit()


def _received(raw: Any, epoch: int, login: Login) -> dict[str, datetime]:
    """Запись прежнего выпуска, другой регистрации или другой учётки о повторе замера не говорит."""
    if not isinstance(raw, dict) or (raw.get("epoch"), raw.get("login")) != (epoch, list(login)):
        return {}
    try:
        return {measured: datetime.fromisoformat(at) for measured, at in raw.get("received", {}).items()}
    except (AttributeError, TypeError, ValueError):
        return {}


async def read_broker_accounts(s: AsyncSession,
                               now: datetime | None = None) -> dict[str, StoredAccount]:
    """Принципал → последний ответ о его учётке, только чтение, без блокировок.

    Берётся самая новая регистрация принципала. Она в архиве или их две с одним временем — старые не
    подменяют её: принципала нет в ответе, о нём ничего не известно.
    Устаревший ответ остаётся записью без учётки: его прогоны держат долю всех имён провайдера."""
    row, now = RoomLeaseInstanceRow, now or datetime.now(UTC)
    newest = select(row.principal, func.max(row.created_at).label("at")).where(
        row.principal.startswith(BROKER_PREFIX)).group_by(row.principal).subquery()
    rows = await s.execute(select(
        row.principal, row.instance_id, row.epoch, row.client_info, row.last_seen_at).join(
        newest, (newest.c.principal == row.principal) & (newest.c.at == row.created_at)))
    latest: dict[str, list[StoredAccount | None]] = {}
    for principal, instance_id, epoch, info, seen in rows:
        latest.setdefault(principal, []).append(None if is_archived(info, seen) else _stored(
            principal, instance_id, epoch, (info or {}).get(ACCOUNT_KEY), now))
    return {principal: accounts[0] for principal, accounts in latest.items()
            if len(accounts) == 1 and accounts[0] is not None}


def _stored(principal: str, instance_id: str, epoch: int, raw: Any,
            now: datetime) -> StoredAccount | None:
    if not isinstance(raw, dict) or raw.get("epoch") != epoch:
        return None
    try:
        provider, name = raw["login"]
        at = datetime.fromisoformat(raw["answered_at"])
        fresh = -CLOCK_SKEW <= now - at <= CAPACITY_FRESH
    except (KeyError, TypeError, ValueError):
        return None
    return StoredAccount(principal, instance_id, (provider, name),
                         _account(raw.get("account")) if fresh else None, at,
                         _received(raw, epoch, (provider, name)))


def _account(raw: Any) -> BrokerAccount | None:
    """Бот и читатель бывают разных выпусков: незнакомый вид записи — учётка неизвестна."""
    try:
        return BrokerAccount(**{
            **raw,
            "quota_windows": tuple(BrokerQuotaWindow(**w) for w in raw["quota_windows"]),
            "absent_windows": tuple(BrokerAbsentWindow(**w) for w in raw["absent_windows"])})
    except (KeyError, TypeError):
        return None
