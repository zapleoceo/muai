"""Раз в час читает личную историю Poster и сохраняет остаток, чеки, пополнения и дивиденды."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import partial

from vera_shared.finance import deposit_repo, repo
from vera_shared.finance.deposit_repo import (
    CAFE,
    DIVIDEND,
    MISSING,
    OP_TYPE,
    ORDER,
    TOPUP,
    Check,
)
from vera_shared.finance.repo import SyncResult

from dashboard.console.finance import (
    balances,
    ledger,
    poster,
    poster_coverage,
    poster_names,
    poster_owner,
    poster_review,
)
from dashboard.console.studio_team import state as st
from dashboard.loops import pause

log = logging.getLogger(__name__)
HOUR = 3600
RETRY = 600
BEGIN = poster_coverage.BEGIN
WINDOW = timedelta(days=366)
OVERLAP = timedelta(days=31)  # запись могли исправить или удалить уже после закрытия
PAUSE = 1  # между шагами загрузки истории
RETRIES = 10  # дней с неразобранными чеками за проход; каждый — не чаще раза в сутки
# Правила принадлежности меняются только с перезапуском, поэтому после него движение денег читается с начала.
_flow_cursor: dict[str, int] = {}


async def _save_balance(total: Decimal) -> None:
    now = datetime.now(st.TZ)
    day, value = now.date().isoformat(), format(total, "f")
    async with st.atomic():
        doc = await st.find(balances.STORE, poster.CURRENCY) or {}
        points = doc.get("snapshots", [])
        old = next((p for p in points if p["day"] == day and p["account"].casefold() == poster_names.ACCOUNT.casefold()), None)
        if old and old.get("provider") != poster_names.SOURCE:
            return
        point = {"account": poster_names.ACCOUNT, "day": day, "balance": value, "provider": poster_names.SOURCE,
                 "observed_at": now.isoformat(timespec="seconds")}
        await st.edit(balances.STORE, poster.CURRENCY, doc.get("rev", 0),
                      {**doc, "snapshots": [*(p for p in points if p is not old), point]})


async def _balance(scope: str) -> SyncResult:
    await _save_balance(await poster.balance())
    return SyncResult(ok=True)


async def _save(scope: str, found: list[Check], source: str) -> int:
    written, ref = 0, poster_names.SOURCE + ":" + scope
    for suffix, name, kind, ops in (("", poster_names.ACCOUNT, "deposit", (OP_TYPE, TOPUP)),
                                    (CAFE, poster_names.CAFE_ACCOUNT, "cafe", (ORDER, DIVIDEND))):
        if rows := [c for c in found if c.op in ops]:
            account = await deposit_repo.account(ref + suffix, name, poster.CURRENCY, kind)
            written += await deposit_repo.save_checks(account, rows, currency=poster.CURRENCY, source=poster_names.SOURCE + ":" + source)
    return written


def _end_ms(end: date) -> int:
    return int(datetime.combine(end, time(), st.TZ).timestamp() * 1000)


async def _checks(start: date, end: date, scope: str, asked: Iterable[str] = ()) -> SyncResult:
    """Неразобранный чек уходит в список ожидания, поэтому курсор двигается всегда. asked — повтор чеков из списка."""
    ticket = await poster_coverage.begin(scope, "checks", start, end)
    answer = await poster.checks(start, end)
    written = await _save(scope, answer.found, poster.CHECKS)
    left = await poster_review.remember(scope, answer.skipped, answer.clear)
    await poster_coverage.finish(scope, "checks", ticket, complete=not answer.skipped,
                                history_cursor=None if asked else _end_ms(end))
    return SyncResult(ok=True, imported=written, cursor_ms=None if asked else _end_ms(end), ret_msg=f"skipped:{left}")


async def _retry(scope: str) -> bool:
    done = True
    for (start, end), numbers in poster_review.due(await poster_review.load(scope), RETRIES).items():
        await poster_review.remember(scope, {}, asked=numbers)
        done &= await _read(poster_names.CHECKS, scope, partial(_checks, start, end, asked=numbers))
        await asyncio.sleep(PAUSE)
    return done


async def _cashflow(start: date, end: date, scope: str) -> SyncResult:
    ref = poster_names.SOURCE + ":" + scope
    stored = {TOPUP: await deposit_repo.active(ref, TOPUP), DIVIDEND: await deposit_repo.active(ref + CAFE, DIVIDEND)}
    decisions = (await poster_review.load(scope)).get("decisions", {})
    asked = {(op, n) for op, rows in stored.items() for n in rows
            if (d := decisions.get(poster_owner.key(op, n))) and d["mine"]}
    stream = poster.coverage_stream()
    ticket = await poster_coverage.begin(scope, stream, start, end)
    flow = await poster.cashflow(start, end, stored, asked)
    known, everywhere = {(c.op, c.number) for c in flow.found}, set().union(*flow.seen.values())
    for op, rows in stored.items():
        for n, r in rows.items():
            seen = flow.seen.get((op, r["category"]))
            if seen is None or n in seen or (op, n) in known or not start <= r["day"] <= end:
                continue
            # Операция прочитана в другой категории — её перенесли. Не нашлась или не разобрана — это ещё не удаление.
            flow.found.append(Check(n, "removed", op=op) if n in everywhere - flow.unclear else Check(
                n, MISSING, op=op, method=r["method"], proof=r["proof"], category=r["category"], comment=r["comment"]))
    written = await _save(scope, flow.found, poster.CASHFLOW)
    left = await poster_review.unclear_flow(scope, flow.unclear, everywhere, afresh=start == BEGIN)
    await poster_coverage.finish(scope, stream, ticket, complete=poster.reads(TOPUP) and not flow.unclear)
    return SyncResult(ok=True, imported=written, cursor_ms=_end_ms(end), ret_msg=f"skipped:{left}")


async def _read(endpoint: str, scope: str, step: Callable[[str], Awaitable[SyncResult]]) -> bool:
    try:
        result = await step(scope)
    except poster.FAILURES as exc:
        result = SyncResult(ok=False, ret_code=getattr(exc, "code", None), ret_msg=type(exc).__name__)
        log.warning("Poster %s: %s", endpoint, type(exc).__name__)
    await repo.record_sync(poster_names.SOURCE, scope, endpoint, result)
    return result.ok


async def _history(endpoint: str, scope: str, step: Callable[[date, date, str], Awaitable[SyncResult]]) -> bool:
    """Вся история окнами по году от сохранённого курсора; его двигает сам шаг, поэтому обрыв продолжается с того же места."""
    today = ledger.today()
    cursor = (_flow_cursor.get(scope) if endpoint == poster.CASHFLOW
              else (await poster_review.load(scope)).get("checks_history_cursor"))
    while True:
        start = datetime.fromtimestamp(cursor / 1000, st.TZ).date() - OVERLAP if cursor else BEGIN
        end = min(start + WINDOW, today)
        if not await _read(endpoint, scope, partial(step, start, end)):
            return False
        cursor = _end_ms(end)
        if endpoint == poster.CASHFLOW:
            _flow_cursor[scope] = cursor
        if end == today:
            return True
        await asyncio.sleep(PAUSE)


async def tick() -> int:
    if not poster.configured():
        return HOUR
    scope = poster.account_scope()
    done = [await _read(poster.CLIENT, scope, _balance), await _history(poster_names.CHECKS, scope, _checks),
            await _retry(scope)]
    if poster.cashflow_enabled():
        done.append(await _history(poster.CASHFLOW, scope, _cashflow))
    return HOUR if all(done) else RETRY


async def loop() -> None:
    while True:
        try:
            delay = await tick()
        except Exception as exc:
            log.warning("Poster refresh: %s", type(exc).__name__)
            delay = RETRY
        await pause(delay)
