"""Учётка и лимиты брокера серверного исполнителя (`BrokerExecutor`, broker_adapter.py).

Отчёт паспорта `office_report` (limits_source=broker_spend) и последний ответ брокера в базе для
сервера MCP (broker_account_store.py). Обе записи — справка: такт прогонов важнее."""
from __future__ import annotations

import logging
import time
from typing import Any

from vera_shared.office.executors.broker_account_store import save_broker_account
from vera_shared.office.executors.broker_config import HOST_NAME, BrokerWorker
from vera_shared.office.executors.broker_executor_state import (
    CLAIM_EVERY_S,
    LOGGER,
    ExecutorState,
)
from vera_shared.office.executors.broker_port import BrokerAccount, BrokerRefused
from vera_shared.office.registry.passport import Profile, UsageReport, office_report

log = logging.getLogger(LOGGER)

#: лимиты учётки брокера пишутся не чаще отчёта паспорта, если процент не менялся
ACCOUNT_REPORT_EVERY_S = 30 * 60.0
#: ответ брокера для других процессов; чаще CAPACITY_FRESH, иначе он устаревал бы между записями
STORE_EVERY_S = 20.0
LIMITS_SOURCE = "broker_spend"
#: лимиты неизвестны: причина брокера → limits_source (колонка на 16 знаков)
UNKNOWN_SOURCES = {"login_unconfirmed": "broker_login", "not_measured": "broker_unread",
                   "provider_no_data": "broker_no_data"}

AccountKey = tuple[str, str | None, tuple[tuple[str, float, str], ...], str | None]


def account_key(account: BrokerAccount | None) -> AccountKey | None:
    """Что меняет отчёт сразу: учётка, тариф, процент и срок сброса окон, причина их отсутствия."""
    if account is None:
        return None
    return (account.account_id, account.plan,
            tuple((w.window, w.percent_used, w.resets_at) for w in account.quota_windows),
            account.quota_unknown)


def account_limits(account: BrokerAccount | None) -> list[dict[str, Any]] | None:
    """Окна для UsageReport.limits в форме самоотчёта сессии; окон нет — None."""
    if account is None or not account.quota_windows:
        return None
    return [{"window": w.window, "percent_used": w.percent_used, "resets_at": w.resets_at,
             "measured_at": w.measured_at} for w in account.quota_windows]


def limits_source(account: BrokerAccount | None) -> str:
    """broker_spend, когда окна есть; иначе почему их нет, без причины брокера — unknown."""
    if account is None:
        return "unknown"
    if account.quota_windows:
        return LIMITS_SOURCE
    return UNKNOWN_SOURCES.get(account.quota_unknown or "", "unknown")


def account_profile(worker: BrokerWorker, account: BrokerAccount | None) -> Profile:
    """Профиль hello и отчёта: тариф и имя учётки — из брокера, email не заполняется."""
    return Profile(model={"declared": worker.model}, hardware={"name": HOST_NAME},
                   plan=account.plan if account else None,
                   broker_account=account.account_id if account else None)


class AccountReports(ExecutorState):
    async def sync_account(self) -> bool:
        """Учётка и окна лимитов брокера → office_report (limits_source=broker_spend).

        Пишется при смене учётки, тарифа, процента или срока сброса, а при тех же значениях —
        не чаще ACCOUNT_REPORT_EVERY_S. Брокер без поля account ничего не пишет; пропавшие окна
        пишутся один раз как limits=None, чтобы прежние значения не выглядели свежими.
        Ёмкость читается сама, если на этом круге её не читали (все слоты заняты, пауза).
        True — отчёт записан."""
        now = time.monotonic()
        if now - self._account_at >= CLAIM_EVERY_S:
            try:
                self._seen(await self._broker.capacity(self.worker.capability))
            except BrokerRefused:
                return False  # брокер молчит: прежний отчёт остаётся, новых сведений нет
        key = account_key(self._account)
        changed = key != self._reported
        if not changed and (key is None or not key[2]
                            or now - self._reported_at < ACCOUNT_REPORT_EVERY_S):
            return False
        h = self._held()
        try:
            await office_report(h.principal, h.instance, UsageReport(
                profile=account_profile(self.worker, self._account),
                limits=account_limits(self._account),
                limits_source=limits_source(self._account)))
        except Exception as exc:  # отчёт — справка: такт прогонов важнее, повтор на следующем
            log.warning("%s: broker account not reported: %s", h.principal, type(exc).__name__)
            return False
        self._reported, self._reported_at = key, now
        return True

    async def _store_account(self) -> None:
        """Ответ брокера — в базу для сервера MCP (broker_account_store.py), только при расчёте.
        Молчащий брокер ничего не обновляет: запись сама становится устаревшей."""
        at, now = self._capacity_at, time.monotonic()
        if (self._board is None or self._board.mode == "off" or at is None
                or self._account_at <= self._stored_at
                or (self._account == self._stored and now - self._stored_at < STORE_EVERY_S)):
            return
        h = self._held()
        try:
            await save_broker_account(h.principal, h.instance, self.login, self._account, at)
        except Exception as exc:  # запись для других процессов: такт прогонов важнее
            log.warning("%s: broker answer not stored: %s", h.principal, type(exc).__name__)
            return
        self._stored, self._stored_at = self._account, now
