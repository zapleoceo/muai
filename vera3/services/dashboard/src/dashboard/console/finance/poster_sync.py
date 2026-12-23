"""Раз в час читает личную историю Poster: остаток — в «Остатки», чеки, пополнения и дивиденды — справочно."""
from __future__ import annotations

import asyncio
import logging
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import partial

from vera_shared.finance import deposit_repo, repo
from vera_shared.finance.deposit_repo import (
    CAFE,
    CHARGED,
    DIVIDEND,
    OP_TYPE,
    ORDER,
    TOPUP,
    Check,
)
from vera_shared.finance.repo import SyncResult

from dashboard.console.finance import balances, ledger, poster
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
SOURCE = "poster"
ACCOUNT = "Депозит Veranda"
CAFE_ACCOUNT = "Veranda · заказы и выплаты"
HOUR = 3600
RETRY = 600
CHECKS = poster.CHECKS + ":history"
BEGIN = date(2023, 1, 1)
WINDOW = timedelta(days=366)
OVERLAP = timedelta(days=31)  # запись могли исправить или удалить уже после закрытия
PAUSE = 1  # между шагами загрузки истории
# Правила принадлежности меняются только с перезапуском, поэтому после него движение денег читается с начала.
_flow_cursor: dict[str, int] = {}
_METHODS = {"cash": "наличными", "card": "картой", "cash+card": "наличными и картой", "account": "по безналу"}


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


async def _save(scope: str, found: list[Check], source: str) -> int:
    written, ref = 0, SOURCE + ":" + scope
    for suffix, name, kind, ops in (("", ACCOUNT, "deposit", (OP_TYPE, TOPUP)),
                                    (CAFE, CAFE_ACCOUNT, "cafe", (ORDER, DIVIDEND))):
        if rows := [c for c in found if c.op in ops]:
            account = await deposit_repo.account(ref + suffix, name, poster.CURRENCY, kind)
            written += await deposit_repo.save_checks(account, rows, currency=poster.CURRENCY, source=SOURCE + ":" + source)
    return written


def _end_ms(end: date) -> int:
    return int(datetime.combine(end, time(), st.TZ).timestamp() * 1000)


async def _checks(skipped: set[str], start: date, end: date, scope: str) -> SyncResult:
    """skipped копится за весь проход. Пока он не пуст, курсор стоит, и следующий проход снова читает с этого места."""
    found, unclear = await poster.checks(start, end)
    skipped |= unclear
    written = await _save(scope, found, poster.CHECKS)
    return SyncResult(ok=True, imported=written, cursor_ms=None if skipped else _end_ms(end), ret_msg=f"skipped:{len(skipped)}")


async def _cashflow(start: date, end: date, scope: str) -> SyncResult:
    ref = SOURCE + ":" + scope
    stored = {TOPUP: await deposit_repo.active(ref, TOPUP), DIVIDEND: await deposit_repo.active(ref + CAFE, DIVIDEND)}
    known = {n: r["comment"] for n, r in stored[TOPUP].items() if r["proof"] == poster.BY_CLIENT}
    flow = await poster.cashflow(start, end, known)
    proven = {(c.op, c.number) for c in flow.found}
    # Пустой ответ по категории — не доказательство удаления её записей.
    flow.found += [Check(n, "removed", op=op) for op, rows in stored.items() for n, r in rows.items()
                   if start <= r["day"] <= end and flow.seen.get((op, r["category"])) and (op, n) not in proven]
    written = await _save(scope, flow.found, poster.CASHFLOW)
    return SyncResult(ok=True, imported=written, cursor_ms=_end_ms(end), ret_msg=f"unconfirmed:{flow.unconfirmed}")


async def _read(endpoint: str, scope: str, step: Callable[[str], Awaitable[SyncResult]]) -> bool:
    try:
        result = await step(scope)
    except poster.FAILURES as exc:
        result = SyncResult(ok=False, ret_code=getattr(exc, "code", None), ret_msg=type(exc).__name__)
        log.warning("Poster %s: %s", endpoint, type(exc).__name__)
    await repo.record_sync(SOURCE, scope, endpoint, result)
    return result.ok


async def _history(endpoint: str, scope: str, step: Callable[[date, date, str], Awaitable[SyncResult]]) -> bool:
    """Вся история окнами по году от сохранённого курсора; его двигает сам шаг, поэтому обрыв продолжается с того же места."""
    today = ledger.today()
    cursor = (_flow_cursor.get(scope) if endpoint == poster.CASHFLOW
              else (await repo.sync_position(SOURCE, scope, endpoint)).cursor_ms)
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
    done = [await _read(poster.CLIENT, scope, _balance), await _history(CHECKS, scope, partial(_checks, set()))]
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
        await asyncio.sleep(delay)


def _status(row: dict | None) -> str:
    if row is None:
        return "ещё не читалось"
    if row["last_ok_at"] is None or row["last_attempt_at"] > row["last_ok_at"]:
        code = f" (код {row['ret_code']})" if row["ret_code"] is not None else ""
        return f"последнее чтение не удалось{code}, показаны прежние данные" if row["last_ok_at"] else f"нет данных, чтение не удалось{code}"
    return "прочитано"


def _note(op: str, state: str, method: str | None) -> str:
    if state != CHARGED:
        return "Чек отменён или изменён, списания нет" if op == OP_TYPE else "Отменено или изменено в Poster"
    how = _METHODS.get(method or "", "способ не указан")
    return {OP_TYPE: "Оплата с депозита · в расходы не входит",
            ORDER: "Заказ без оплаты" if method == "free" else f"Заказ оплачен: {how} · справочно, в расходы не входит",
            TOPUP: f"Депозит: {how} · перевод, в доходы и расходы не входит",
            DIVIDEND: f"Дивиденды: {how} · справочно, в доходы не входит"}[op]


def _item(row: dict) -> dict:
    op, amount, live = row["op"], Decimal(str(row["amount"])), row["state"] == CHARGED
    return {"id": f"deposit:{row['id']}", "movement_day": str(row["day"]), "day": str(row["day"]),
            "account": ACCOUNT if op in (OP_TYPE, TOPUP) else CAFE_ACCOUNT, "currency": row["currency"],
            "amount": format(abs(amount), "f"), "sign": "" if not live or not amount else "+" if amount > 0 else "−",
            "kind": op, "title": row["description"], "note": _note(op, row["state"], row["method"]),
            "account_source": "Poster", "account_owner": "self", "origin": "deposit",
            "status": "cancelled" if not live else "funding_unknown" if op == OP_TYPE else "reference"}


def propose(items: list[dict], others: list[dict]) -> None:
    """Возможная пара в банке или журнале: та же сумма, направление и близкий день, без второго варианта. Только подсказка."""
    amounts = defaultdict(list)
    for other in others:
        if other["kind"] in ("income", "expense", "transfer") and other["amount"] and not other.get("outside_owner"):
            amounts[other["currency"], Decimal(other["amount"])].append(other)
    pairs = []
    for row in items:
        if not row["sign"] or row["kind"] == OP_TYPE:
            continue
        # Деньги пришли владельцу: выплаченные дивиденды и возврат с депозита.
        kind = "income" if (row["kind"] == DIVIDEND) == (row["sign"] == "+") and row["kind"] != ORDER else "expense"
        day, days = date.fromisoformat(row["movement_day"]), 3 if row["kind"] == DIVIDEND else 1
        pairs += [(row, other) for other in amounts[row["currency"], Decimal(row["amount"])]
                  if other["kind"] in (kind, "transfer")
                  and abs((date.fromisoformat(other["movement_day"]) - day).days) <= days]
    uses = Counter(id(one) for pair in pairs for one in pair)
    for row, other in pairs:
        if uses[id(row)] == uses[id(other)] == 1:
            row["match"] = other["id"]
            row["note"] += f" · возможно, та же операция: {other['title']}, {other['movement_day']}"


async def _reconciled(rows: list[dict]) -> str:
    """Пополнения минус списания против остатка: разница — то, чего Poster не показал."""
    doc = await st.find(balances.STORE, poster.CURRENCY) or {}
    points = [p for p in doc.get("snapshots", []) if p["account"] == ACCOUNT and p.get("provider") == SOURCE]
    if not points:
        return ""
    total = {op: sum(Decimal(str(r["amount"])) for r in rows if r["op"] == op and r["state"] == CHARGED)
             for op in (TOPUP, OP_TYPE)}
    left = Decimal(max(points, key=lambda p: p["day"])["balance"])
    gap = left - total[TOPUP] - total[OP_TYPE]
    text = f" Сверка депозита: пополнения {total[TOPUP]:f}, списания {-total[OP_TYPE]:f}, остаток {left:f} {poster.CURRENCY}"
    return text + (f"; не объяснено {gap:f}." if gap else "; сходится.")


def _counted(row: dict | None, name: str, text: str) -> str:
    """Счётчик последнего чтения из ret_msg вида «имя:число»."""
    key, _, count = str((row or {}).get("ret_msg") or "").partition(":")
    return f", {text}: {count}" if key == name and count != "0" else ""


def _flow_status(row: dict | None) -> str:
    if not poster.cashflow_enabled():
        return "не настроены"
    return _status(row) + _counted(row, "unconfirmed", f"за последние {OVERLAP.days} дней ждут подтверждения владельца")


async def overview(through: str) -> tuple[list[dict], list[dict], dict]:
    """История, строка подключения и покрытие источника для обзора Финансов."""
    if not poster.configured():
        return [], [], {"source": ACCOUNT, "status": "Чтение выключено: ключ, аккаунт и клиент Poster не подтверждены."}
    scope = poster.account_scope()
    state = {r["endpoint"]: r for r in await repo.scope_report(SOURCE, scope)}
    contact = (state.get(poster.CLIENT) or {}).get("last_ok_at")
    rows = [r for r in await deposit_repo.entries(SOURCE + ":" + scope) if str(r["day"]) <= through]
    connection = {"account": ACCOUNT, "currency": poster.CURRENCY, "connection": "Poster",
                  "contact": contact.replace(tzinfo=UTC).isoformat() if contact else None}
    coverage = {"source": ACCOUNT, "status": (
        f"Остаток: {_status(state.get(poster.CLIENT))}. Списания по чекам и заказы: {_status(state.get(CHECKS))}"
        f"{_counted(state.get(CHECKS), 'skipped', 'пропущено чеков с непонятной оплатой')}. "
        f"Пополнения и дивиденды: {_flow_status(state.get(poster.CASHFLOW))}. "
        "Записи Poster показаны справочно, в доходы и в расходы не входят." + await _reconciled(rows))}
    return [_item(r) for r in rows], [connection], coverage
