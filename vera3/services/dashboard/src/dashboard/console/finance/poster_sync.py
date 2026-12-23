"""Раз в час читает депозит Poster: остаток — в «Остатки», списания по чекам — отдельно от расходов."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from vera_shared.finance import deposit_repo, repo
from vera_shared.finance.repo import SyncResult

from dashboard.console.finance import balances, ledger, poster
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
SOURCE = "poster"
ACCOUNT = "Депозит Veranda"
HOUR = 3600
RETRY = 600
HISTORY = timedelta(days=365)
OVERLAP = timedelta(days=31)  # чек могли исправить или удалить уже после закрытия


async def _save_balance(total: Decimal) -> None:
    now = datetime.now(st.TZ)
    day, value = now.date().isoformat(), format(total, "f")
    async with st.atomic():
        doc = await st.find(balances.STORE, poster.CURRENCY) or {}
        points = doc.get("snapshots", [])
        old = next((p for p in points if p["day"] == day and p["account"].casefold() == ACCOUNT.casefold()), None)
        if old and old.get("provider") != SOURCE:
            return
        point = {"account": ACCOUNT, "day": day, "balance": value, "provider": SOURCE,
                 "observed_at": now.isoformat(timespec="seconds")}
        await st.edit(balances.STORE, poster.CURRENCY, doc.get("rev", 0),
                      {**doc, "snapshots": [*(p for p in points if p is not old), point]})


async def _balance(scope: str) -> SyncResult:
    await _save_balance(await poster.balance())
    return SyncResult(ok=True)


async def _checks(scope: str) -> SyncResult:
    today = ledger.today()
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    cursor = (await repo.sync_position(SOURCE, scope, poster.CHECKS)).cursor_ms
    start = datetime.fromtimestamp(cursor / 1000, st.TZ).date() - OVERLAP if cursor else today - HISTORY
    found = await poster.checks(start, today)
    account = await deposit_repo.account(SOURCE + ":" + scope, ACCOUNT, poster.CURRENCY)
    written = await deposit_repo.save_checks(account, found, currency=poster.CURRENCY,
                                             source=SOURCE + ":" + poster.CHECKS)
    return SyncResult(ok=True, imported=written, cursor_ms=now_ms)


async def _read(endpoint: str, scope: str, step: Callable[[str], Awaitable[SyncResult]]) -> bool:
    try:
        result = await step(scope)
    except poster.FAILURES as exc:
        result = SyncResult(ok=False, ret_code=getattr(exc, "code", None), ret_msg=type(exc).__name__)
        log.warning("Poster %s: %s", endpoint, type(exc).__name__)
    await repo.record_sync(SOURCE, scope, endpoint, result)
    return result.ok


async def tick() -> int:
    if not poster.configured():
        return HOUR
    scope = poster.account_scope()
    done = [await _read(poster.CLIENT, scope, _balance), await _read(poster.CHECKS, scope, _checks)]
    return HOUR if all(done) else RETRY


async def loop() -> None:
    while True:
        try:
            delay = await tick()
        except Exception as exc:
            log.warning("Poster refresh: %s", type(exc).__name__)
            delay = RETRY
        await asyncio.sleep(delay)


def _status(row: dict | None) -> str:
    if row is None:
        return "ещё не читалось"
    if row["last_ok_at"] is None or row["last_attempt_at"] > row["last_ok_at"]:
        code = f" (код {row['ret_code']})" if row["ret_code"] is not None else ""
        return f"последнее чтение не удалось{code}, показаны прежние данные" if row["last_ok_at"] else f"нет данных, чтение не удалось{code}"
    return "прочитано"


async def overview(through: str) -> tuple[list[dict], list[dict], dict]:
    """Списания, строка подключения и покрытие источника для обзора Финансов."""
    if not poster.configured():
        return [], [], {"source": ACCOUNT, "status": "Чтение выключено: ключ, аккаунт и клиент Poster не подтверждены."}
    scope = poster.account_scope()
    state = {r["endpoint"]: r for r in await repo.scope_report(SOURCE, scope)}
    contact = (state.get(poster.CLIENT) or {}).get("last_ok_at")
    items = [{"id": f"deposit:{r['id']}", "movement_day": str(r["day"]), "day": str(r["day"]),
              "account": ACCOUNT, "currency": r["currency"], "amount": format(abs(Decimal(str(r["amount"]))), "f"),
              "kind": "deposit_charge", "title": r["description"], "account_source": "Poster",
              "account_owner": "self", "origin": "deposit",
              "status": "funding_unknown" if r["state"] == deposit_repo.CHARGED else "cancelled"}
             for r in await deposit_repo.charges(SOURCE + ":" + scope) if str(r["day"]) <= through]
    connection = {"account": ACCOUNT, "currency": poster.CURRENCY, "connection": "Poster",
                  "contact": contact.replace(tzinfo=UTC).isoformat() if contact else None}
    coverage = {"source": ACCOUNT, "status": (
        f"Остаток: {_status(state.get(poster.CLIENT))}. Списания по чекам: {_status(state.get(poster.CHECKS))}. "
        "Источник пополнений неизвестен, поэтому списания показаны отдельно и в расходы не входят.")}
    return items, [connection], coverage
