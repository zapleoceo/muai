"""Что впереди: планы и долги владельца, обязательства, регулярные операции и зарплата. Каждая строка говорит, на чём основана."""
from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import inspect
from vera_shared.db.engine import get_session
from vera_shared.finance import obligations

from dashboard.console.finance import calendar_api, ledger, recurring, scope
from dashboard.console.finance.recurring import Move, Series

EXPECTED, OVERDUE, MISSED = "expected", "overdue", "missed"
KIND = {"bill": "Платёж по плану", "payable": "Я должен", "receivable": "Мне должны"}
OVERDUE_FROM = timedelta(days=366)
_PAY = re.compile(r"зарплат|заработн|заробітн|salary|payroll", re.IGNORECASE)


def _ru(day: str | date) -> str:
    return ".".join(reversed(str(day).split("-")))


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def planned(rows: list[dict], month: str) -> list[dict]:
    """Непогашенные записи журнала: срок в этом месяце, а в текущем ещё и просроченные раньше."""
    today = ledger.today().isoformat()
    found = []
    for row in ledger.dashboard(rows, month)["pending"]:
        due = row["day"][:7]
        if due != month and not (due < month == today[:7]):
            continue
        monthly = row.get("repeat") == "monthly"
        outside = "self" != row.get("account_owner", "self") or "self" != row.get("payer", "self")
        found.append({
            "key": f"plan:{row['id']}:{row['day']}", "day": row["day"], "title": row["title"], "kind": KIND[row["kind"]],
            "direction": "in" if row["kind"] == "receivable" else "out", "amount": row["amount"], "min": None, "max": None,
            "currency": row["currency"], "estimate": False, "outside": outside,
            "status": OVERDUE if row["day"] < today else EXPECTED, "record": row,
            "basis": "Ваша запись в журнале" + (", повторяется каждый месяц" if monthly else "")
                     + (". Участник не вы, в суммы не входит" if outside else "")})
    return found


async def _has_plan() -> bool:
    async with get_session() as s:
        return await (await s.connection()).run_sync(lambda conn: inspect(conn).has_table("fin_plan_items"))


async def owed(start: date, end: date) -> list[dict]:
    """Платежи обязательств; плавающий срок стоит по крайней дате."""
    if not await _has_plan():
        return []
    today = ledger.today()
    since = min(start, today - OVERDUE_FROM) if start <= today < end else start
    found = []
    for item in await obligations.plan_feed(await scope.confirmed_refs(), since, end - timedelta(days=1)):
        day = item["due_on"] or item["due_latest"]
        found.append({
            "key": f"owed:{item['id']}", "day": str(day), "title": item["title"], "kind": "Обязательство",
            "direction": "in" if item["direction"] == "owed_to_me" else "out",
            "amount": None if item["amount"] is None else _plain(Decimal(str(item["amount"]))), "min": None, "max": None,
            "currency": item["currency"], "estimate": bool(item["amount_is_estimate"]), "outside": False,
            "status": OVERDUE if str(day) < today.isoformat() else EXPECTED,
            "basis": "Ваше обязательство" + (f", срок плавающий: {item['due_text']}" if item["floating"] else "")})
    return found


def _regular(series: Series, due: date, today: date) -> dict:
    last, recent = series.last, [m.amount for m in series.moves[-3:]]
    what = "списаний" if last.direction == "out" else "поступлений"
    dates = ", ".join(_ru(m.day) for m in series.moves[-3:])
    return {
        "key": f"regular:{recurring.key(last.name)}:{last.currency}:{last.direction}:{due}", "day": due.isoformat(), "title": last.name,
        "kind": "Регулярный платёж" if last.direction == "out" else "Регулярный доход", "direction": last.direction,
        "amount": _plain(last.amount), "min": _plain(min(recent)), "max": _plain(max(recent)), "currency": last.currency,
        "estimate": True, "outside": False, "account": last.account, "status": MISSED if due < today else EXPECTED,
        "basis": f"Прогноз: {what} примерно раз в месяц подряд {len(series.moves)}, последние {dates}"}


def regular(moves: list[Move], start: date, today: date, taken: set[tuple[str, str]]) -> list[dict]:
    """Прогноз по рядам. То, что владелец уже запланировал сам, второй раз не показывается."""
    return [_regular(series, due, today) for series in recurring.find(moves, today)
            if (due := series.due(start)) and (recurring.key(series.last.name), series.last.currency) not in taken]


def salary(moves: list[Move], month: str) -> list[dict]:
    known = [{"id": f"move:{n}", "kind": "income", "day": m.day.isoformat(), "title": m.name, "account": m.account,
              "currency": m.currency, "amount": str(m.amount), "category": "salary" if _PAY.search(f"{m.name} {m.topic}") else ""}
             for n, m in enumerate(moves) if m.direction == "in"]
    found = []
    for item in calendar_api.build_forecast(known, month, ledger.today())["incomes"]:
        if item["category"] != "salary" or item["status"] == "received":
            continue
        count = item["sample_count"]
        if item["status"] == "awaiting_evidence" and not count:
            continue  # ни одного прошлого поступления: ждать было нечего, тревоги нет
        found.append({
            "key": f"salary:{item['key']}:{item['day']}", "day": item["day"], "title": item["title"], "kind": "Зарплата",
            "direction": "in", "amount": item["max"], "min": item["min"], "max": item["max"], "currency": item["currency"],
            "estimate": True, "outside": False, "status": MISSED if item["status"] == "awaiting_evidence" else EXPECTED,
            "basis": f"Прогноз: обычный срок зарплаты {_ru(item['start'])} – {_ru(item['end'])}, " + (
                f"сумма по прошлым поступлениям, их {count}" if count else "прошлых поступлений не найдено, сумма неизвестна")})
    return found


async def _month(rows: list[dict], moves: list[Move], month: str) -> list[dict]:
    start, end = ledger.period(month)
    today = ledger.today()
    own = planned(rows, month) + await owed(start, end)
    if month < today.isoformat()[:7]:
        return own  # прошлый месяц не предсказывают
    taken = {(recurring.key(e["title"]), e["currency"]) for e in own if e["day"][:7] == month}
    return own + regular(moves, start, today, taken) + salary(moves, month)


async def read(rows: list[dict], moves: list[Move], month: str) -> list[dict]:
    """Ожидаемое за месяц. В текущем месяце ещё и следующий: в последних числах впереди иначе пусто."""
    found = await _month(rows, moves, month)
    if month == ledger.today().isoformat()[:7]:
        found += await _month(rows, moves, ledger.period(month)[1].isoformat()[:7])
    return sorted(found, key=lambda e: (e["day"], e["title"]))
