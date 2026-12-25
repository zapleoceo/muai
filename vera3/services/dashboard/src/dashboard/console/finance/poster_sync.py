"""Раз в час читает личную историю Poster: остаток — в «Остатки», чеки, пополнения и дивиденды — справочно."""
from __future__ import annotations

import asyncio
import logging
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import partial

from vera_shared.finance import deposit_repo, repo
from vera_shared.finance.deposit_repo import (
    CAFE,
    CHARGED,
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
    poster_owner,
    poster_review,
)
from dashboard.console.studio_team import state as st
from dashboard.loops import pause

log = logging.getLogger(__name__)
SOURCE = "poster"
ACCOUNT = "Депозит Veranda"
CAFE_ACCOUNT = "Veranda · заказы и выплаты"
HOUR = 3600
RETRY = 600
FRESH = timedelta(hours=3)  # как LINK_AGE в finance-unified.js: источник читается раз в час
CHECKS = poster.CHECKS + ":history"
BEGIN = date(2023, 1, 1)
WINDOW = timedelta(days=366)
OVERLAP = timedelta(days=31)  # запись могли исправить или удалить уже после закрытия
PAUSE = 1  # между шагами загрузки истории
RETRIES = 10  # дней с неразобранными чеками за проход; каждый — не чаще раза в сутки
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


async def _checks(start: date, end: date, scope: str, asked: Iterable[str] = ()) -> SyncResult:
    """Неразобранный чек уходит в список ожидания, поэтому курсор двигается всегда. asked — повтор чеков из списка."""
    answer = await poster.checks(start, end)
    written = await _save(scope, answer.found, poster.CHECKS)
    left = await poster_review.remember(scope, answer.skipped, answer.clear)
    return SyncResult(ok=True, imported=written, cursor_ms=None if asked else _end_ms(end), ret_msg=f"skipped:{left}")


async def _retry(scope: str) -> bool:
    done = True
    for (start, end), numbers in poster_review.due(await poster_review.load(scope), RETRIES).items():
        await poster_review.remember(scope, {}, asked=numbers)
        done &= await _read(CHECKS, scope, partial(_checks, start, end, asked=numbers))
        await asyncio.sleep(PAUSE)
    return done


async def _cashflow(start: date, end: date, scope: str) -> SyncResult:
    ref = SOURCE + ":" + scope
    stored = {TOPUP: await deposit_repo.active(ref, TOPUP), DIVIDEND: await deposit_repo.active(ref + CAFE, DIVIDEND)}
    decisions = (await poster_review.load(scope)).get("decisions", {})
    asked = {(op, n) for op, rows in stored.items() for n in rows
            if (d := decisions.get(poster_owner.key(op, n))) and d["mine"]}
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
    return SyncResult(ok=True, imported=written, cursor_ms=_end_ms(end), ret_msg=f"skipped:{left}")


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
    done = [await _read(poster.CLIENT, scope, _balance), await _history(CHECKS, scope, _checks),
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


def _fresh(row: dict | None) -> bool:
    return bool(row and row["last_ok_at"] and row["last_attempt_at"] <= row["last_ok_at"]
                and datetime.now(UTC).replace(tzinfo=None) - row["last_ok_at"] < FRESH)


def _status(row: dict | None, rows: list[dict] | None = None, *ops: str) -> str:
    """«Прочитано» — только свежее удачное чтение без пропусков, давшее хотя бы одну запись. Всё прочее — «неизвестно»."""
    if row is None:
        return "неизвестно, ещё не читалось"
    if not _fresh(row):
        code = f" (код {row['ret_code']})" if row["ret_code"] is not None else ""
        reason = f"чтение не удалось{code}" if not row["last_ok_at"] or row["last_attempt_at"] > row["last_ok_at"] else "давно не читалось"
        return f"неизвестно, {reason}" + (", показаны прежние данные" if row["last_ok_at"] else "")
    count = str(row.get("ret_msg") or "").removeprefix("skipped:")
    if count.isdigit() and count != "0":
        return f"неизвестно, прочитано не всё: не разобрано записей {count}"
    if ops and not _has(rows or [], *ops):
        return "неизвестно, Poster не вернул ни одной записи"
    return "прочитано"


def _has(rows: list[dict], *ops: str) -> bool:
    return any(r["op"] in ops for r in rows)


def _note(op: str, row: dict, mine: bool | None) -> str:
    if row["state"] == MISSING:
        return "Неизвестно: Poster больше не показывает эту операцию, но и не отметил её удалённой"
    if row["state"] != CHARGED:
        return "Чек отменён или изменён, списания нет" if op == OP_TYPE else "Отменено или изменено в Poster"
    how = _METHODS.get(row["method"] or "", "способ неизвестен")
    if mine is None:
        return "Нужно подтвердить"
    if not mine:
        return "Не ваша операция · нигде не учтена"
    return {OP_TYPE: "Оплата с депозита · в расходы не входит",
            ORDER: "Заказ без оплаты" if row["method"] == "free" else f"Заказ оплачен: {how} · справочно, в расходы не входит",
            TOPUP: f"Депозит: {how} · перевод, в доходы и расходы не входит",
            DIVIDEND: f"Дивиденды: {how} · справочно, в доходы не входит"}[op]


def _review(row: dict, owner: poster_owner.Owner) -> str:
    """Какие кнопки нужны: pending — вопрос, auto — своя по правилу, rejected — отказ против правила, decided — решение."""
    if row["op"] not in (TOPUP, DIVIDEND):
        return ""
    if owner.rule and owner.mine:
        return "auto" if row["state"] == CHARGED else ""
    if owner.mine is None:
        return "pending" if row["state"] == CHARGED else ""
    return "rejected" if owner.rule else "decided"


def _item(row: dict, owner: poster_owner.Owner) -> dict:
    op, amount, mine = row["op"], Decimal(str(row["amount"])), owner.mine
    live, unknown = row["state"] == CHARGED, row["state"] == MISSING or row["state"] == CHARGED and mine is None
    cafe = op in (TOPUP, DIVIDEND)
    return {"id": f"deposit:{row['id']}", "movement_day": str(row["day"]), "day": str(row["day"]),
            "account": ACCOUNT if op in (OP_TYPE, TOPUP) else CAFE_ACCOUNT, "currency": row["currency"],
            "amount": format(abs(amount), "f"),
            "sign": "" if not (live and mine and amount) else "+" if amount > 0 else "−",
            "kind": op, "title": row["description"], "note": _note(op, row, mine),
            "review": _review(row, owner),
            "seen": poster_owner.fingerprint(row) if cafe else "",
            "account_source": "Poster", "account_owner": "self" if mine else "unknown", "origin": "deposit",
            "status": "unknown" if unknown else "cancelled" if not (live and mine)
            else "funding_unknown" if op == OP_TYPE else "reference"}


def propose(items: list[dict], others: list[dict]) -> None:
    """Возможная пара в банке или журнале: та же сумма, направление и близкий день, без второго варианта. Только подсказка.

    Перевод не подходит: по нему не видно, пришли деньги владельцу или ушли. Владелец обоих счетов подтверждён.
    """
    amounts = defaultdict(list)
    for other in others:
        if (other["kind"] in ("income", "expense") and other["amount"] and not other.get("outside_owner")
                and other.get("account_owner") == "self"):
            amounts[other["currency"], Decimal(other["amount"])].append(other)
    pairs = []
    for row in items:
        if not row["sign"] or row["kind"] == OP_TYPE or row["account_owner"] != "self":
            continue
        # Деньги пришли владельцу: выплаченные дивиденды и возврат с депозита.
        kind = "income" if (row["kind"] == DIVIDEND) == (row["sign"] == "+") and row["kind"] != ORDER else "expense"
        day, days = date.fromisoformat(row["movement_day"]), 3 if row["kind"] == DIVIDEND else 1
        pairs += [(row, other) for other in amounts[row["currency"], Decimal(row["amount"])]
                  if other["kind"] == kind and abs((date.fromisoformat(other["movement_day"]) - day).days) <= days]
    uses = Counter(id(one) for pair in pairs for one in pair)
    for row, other in pairs:
        if uses[id(row)] == uses[id(other)] == 1:
            row["match"] = other["id"]
            row["note"] += f" · возможно, та же операция: {other['title']}, {other['movement_day']}"


async def _points(through: str = "9999") -> list[poster_owner.Point]:
    """Прочитанные остатки депозита по времени чтения."""
    saved = await st.find(balances.STORE, poster.CURRENCY) or {}
    return sorted((datetime.fromisoformat(p["observed_at"]), Decimal(p["balance"])) for p in saved.get("snapshots", [])
                  if p["account"] == ACCOUNT and p.get("provider") == SOURCE and p["day"] <= through)


async def _reconciled(rows: list[dict], doc: dict, owners: dict, state: dict[str, dict], through: str) -> str:
    """Остаток на начало и конец одного срока против операций за этот же срок. Чего-то не знаем — не сверяем."""
    points = await _points(through)
    if len(points) < 2:
        return " Сверка депозита: неизвестно, нужен остаток хотя бы за два дня."
    (start, opening), (end, closing) = points[0], points[-1]
    inside = [(r, owners[r["id"]].mine) for r in rows if r["op"] in (OP_TYPE, TOPUP) and start < r["at"] <= end]
    read = {name: state.get(name) for name in (poster.CLIENT, CHECKS, poster.CASHFLOW)}
    gaps = [text for text, missing in (
        ("остаток давно не читался", not _fresh(read[poster.CLIENT])),
        ("чеки не прочитаны до конца срока", not _covers(read[CHECKS], end) or not _has(rows, OP_TYPE, ORDER)),
        ("пополнения не читаются", not poster.reads(TOPUP)),
        ("пополнения не прочитаны до конца срока", poster.reads(TOPUP) and (
            not _covers(read[poster.CASHFLOW], end) or _status(read[poster.CASHFLOW], rows, TOPUP) != "прочитано")),
        ("есть неразобранные чеки", any(p["to"] >= f"{start.astimezone(st.TZ):%Y-%m-%d}" for p in doc.get("pending", {}).values())),
        ("есть неподтверждённые пополнения", any(r["state"] == CHARGED and mine is None for r, mine in inside)),
        ("Poster перестал показывать часть операций", any(r["state"] == MISSING and mine is not False for r, mine in inside)),
    ) if missing]
    term = f" Сверка депозита с {start.astimezone(st.TZ):%d.%m.%Y %H:%M} по {end.astimezone(st.TZ):%d.%m.%Y %H:%M}"
    if gaps:
        return f"{term}: неизвестно, {', '.join(gaps)}."
    total = {op: sum(Decimal(str(r["amount"])) for r, mine in inside if r["op"] == op and r["state"] == CHARGED and mine)
             for op in (TOPUP, OP_TYPE)}
    gap = closing - opening - total[TOPUP] - total[OP_TYPE]
    return (f"{term}: было {opening:f}, пополнения {total[TOPUP]:f}, списания {-total[OP_TYPE]:f}, стало {closing:f} "
            f"{poster.CURRENCY}" + (f"; не объяснено {gap:f}." if gap else "; сходится."))


def _covers(row: dict | None, end: datetime) -> bool:
    return _fresh(row) and row["last_ok_at"].replace(tzinfo=UTC) >= end


def _flow_status(op: str, row: dict | None, rows: list[dict], owners: dict) -> str:
    text = _status(row, rows, op) if poster.reads(op) else "неизвестно, чтение не настроено"
    waiting = sum(r["op"] == op and r["state"] == CHARGED and owners[r["id"]].mine is None for r in rows)
    return text + (f", нужно подтвердить: {waiting}" if waiting else "")


async def decide(change: poster_review.Decision) -> dict:
    scope = poster.account_scope()
    row = await poster_review.decide(scope, change)
    decisions = (await poster_review.load(scope)).get("decisions", {})
    rows = await deposit_repo.entries(SOURCE + ":" + scope)
    return _item(row, poster_owner.owners([*(r for r in rows if r["id"] != row["id"]), row], decisions, await _points())[row["id"]])


async def overview(through: str) -> tuple[list[dict], list[dict], dict]:
    """История, строка подключения и покрытие источника для обзора Финансов."""
    if not poster.configured():
        return [], [], {"source": ACCOUNT, "status": "Чтение выключено: ключ, аккаунт и клиент Poster не подтверждены."}
    scope = poster.account_scope()
    state = {r["endpoint"]: r for r in await repo.scope_report(SOURCE, scope)}
    contact = (state.get(poster.CLIENT) or {}).get("last_ok_at")
    doc = await poster_review.load(scope)
    history, flow = await deposit_repo.entries(SOURCE + ":" + scope), state.get(poster.CASHFLOW)
    owners = poster_owner.owners(history, doc.get("decisions", {}), await _points())
    rows = [r for r in history if str(r["day"]) <= through]
    connection = {"account": ACCOUNT, "currency": poster.CURRENCY, "connection": "Poster",
                  "contact": contact.replace(tzinfo=UTC).isoformat() if contact else None}
    coverage = {"source": ACCOUNT, "status": (
        f"Остаток: {_status(state.get(poster.CLIENT))}. Списания по чекам и заказы: {_status(state.get(CHECKS), rows, OP_TYPE, ORDER)}. "
        f"Пополнения: {_flow_status(TOPUP, flow, rows, owners)}. Дивиденды: {_flow_status(DIVIDEND, flow, rows, owners)}. "
        "Записи Poster показаны справочно, в доходы и в расходы не входят."
        + await _reconciled(rows, doc, owners, state, through))}
    return [_item(r, owners[r["id"]]) for r in rows], [connection], coverage
