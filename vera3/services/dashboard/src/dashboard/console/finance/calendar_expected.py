"""Что впереди: планы и долги владельца, обязательства, регулярные операции и зарплата. Каждая строка говорит, на чём основана."""
from __future__ import annotations

import json
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal

from vera_shared.finance import obligations

from dashboard.console.finance import (
    calendar_api,
    calendar_links,
    confidence,
    ledger,
    purpose,
    recurring,
    scope,
)
from dashboard.console.finance.calendar_links import Claim
from dashboard.console.finance.recurring import Move, Series

EXPECTED, OVERDUE, MISSED = "expected", "overdue", "missed"
KIND = {"bill": "Платёж по плану", "payable": "Я должен", "receivable": "Мне должны"}
OVERDUE_FROM = timedelta(days=366)
DOUBT = "Неподтверждённая оценка"
TWICE = "Похоже на деньги, которые уже видны в выписке"
EVERY = {1: "месяц", 3: "квартал", 12: "год"}
MOVED = "Похоже, зарплата перешла на другой счёт: там поступления позже"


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
        outside = any((row.get(who) or "self") != "self" for who in ("account_owner", "payer"))
        found.append({
            "key": f"plan:{row['id']}:{row['day']}", "day": row["day"], "title": row["title"], "kind": KIND[row["kind"]],
            "direction": "in" if row["kind"] == "receivable" else "out", "amount": row["amount"], "min": None, "max": None,
            "currency": row["currency"], "estimate": False, "outside": outside, "unconfirmed": False, "claim": calendar_links.of_record(row),
            "status": OVERDUE if row["day"] < today else EXPECTED, "record": row,
            "basis": "Ваша запись в журнале" + (", повторяется каждый месяц" if monthly else "")
                     + (". Участник не вы, в суммы не входит" if outside else "")})
    return found


async def owed(start: date, end: date) -> list[dict]:
    """Платежи обязательств; плавающий срок стоит по крайней дате."""
    if not await calendar_links.stored():
        return []
    today = ledger.today()
    since = min(start, today - OVERDUE_FROM) if start <= today < end else start
    found = []
    for item in await obligations.plan_feed(await scope.confirmed_refs(), since, end - timedelta(days=1)):
        day = item["due_on"] or item["due_latest"]
        schedule = item.get("schedule") or {}
        if isinstance(schedule, str):
            schedule = json.loads(schedule)
        earliest = None
        if item["floating"] and item["due_latest"]:
            latest = str(item["due_latest"])
            if schedule.get("period") == "once" and schedule.get("due_latest") == latest:
                earliest = schedule.get("due_earliest")
            elif (schedule.get("period") == "monthly" and schedule.get("window") == "month"
                    and schedule.get("day") is None):
                earliest = latest[:7] + "-01"
            try:
                if not earliest or date.fromisoformat(earliest) > date.fromisoformat(latest):
                    earliest = None
            except (TypeError, ValueError):
                earliest = None
        found.append({
            "key": f"owed:{item['id']}", "day": str(day), "title": item["title"], "kind": "Обязательство",
            "direction": "in" if item["direction"] == "owed_to_me" else "out",
            "amount": None if item["amount"] is None else _plain(Decimal(str(item["amount"]))), "min": None, "max": None,
            "currency": item["currency"], "estimate": bool(item["amount_is_estimate"]), "outside": False, "unconfirmed": False,
            "claim": calendar_links.of_obligation(item, item["obligation_id"]),
            "floating": item["floating"], "account_id": schedule.get("account_id"),
            **({"due_start": earliest, "due_end": str(item["due_latest"]), "timing_window": True}
               if earliest else {}),
            "owner_estimate": bool(item["amount_is_estimate"] and schedule.get("estimate") is True
                                   and schedule.get("account_id")),
            "status": OVERDUE if str(day) < today.isoformat() else EXPECTED,
            "basis": "Ваше обязательство" + (", сумма ориентировочная" if item["amount_is_estimate"] else "")
                     + (f", срок плавающий: {item['due_text']}" if item["floating"] else "")})
    return found


def _doubtful(entry: dict, why: str) -> dict:
    """Возможный повтор уже запланированного: виден отдельно, в итоги не входит."""
    return {**entry, "kind": DOUBT, "unconfirmed": True, "basis": f"{entry['basis']}. {why}, в итоги не входит"}


def _regular(series: Series, due: date, today: date) -> dict:
    last, recent = series.last, [m.amount for m in series.moves[-3:]]
    what = "списаний" if last.direction == "out" else "поступлений"
    dates = ", ".join(_ru(m.day) for m in series.moves[-3:])
    sure = confidence.of_series(len(series.moves), series.months, series.mixed)
    limit = monthrange(due.year, due.month)[1]
    plausible = [due.replace(day=min(m.day.day, limit)).isoformat() for m in series.moves[-3:]]
    return {
        "key": f"regular:{recurring.key(last.name)}:{last.currency}:{last.direction}:{last.purpose}:{last.account_id or last.account}:{due}", "day": due.isoformat(),
        "title": last.name, "kind": "Регулярный платёж" if last.direction == "out" else "Регулярный доход",
        "direction": last.direction, "amount": _plain(last.amount), "min": _plain(min(recent)), "max": _plain(max(recent)),
        "currency": last.currency, "estimate": True, "outside": False, "unconfirmed": False, "account": last.account,
        "account_id": last.account_id, "account_source": last.account_source,
        "due_start": min(plausible), "due_end": max(plausible),
        "status": MISSED if due < today else EXPECTED, "category": last.category, "confidence": sure, "samples": len(series.moves),
        "basis": f"Прогноз: {what} примерно раз в {EVERY[series.months]} подряд {len(series.moves)}, последние {dates}"
                 + confidence.said(sure)}


def _is_pay(move: Move) -> bool:
    return move.direction == "in" and move.purpose == purpose.SALARY


def regular(moves: list[Move], start: date, today: date, here: list[Claim], known: list[Claim]) -> list[dict]:
    """Прогноз по рядам. Уже запланированное второй раз не показывается, сомнительное отмечено."""
    mixed, found = calendar_links.divided(moves), []
    ranks = recurring.find((m for m in moves if not _is_pay(m)), today)
    banked = [s.last for s in ranks if s.bank]
    for series in ranks:
        state = calendar_links.regular(series, here, known, mixed)
        if state == calendar_links.COVERED or not (due := series.due(start)):
            continue
        entry = _regular(series, due, today)
        if not series.bank and calendar_links.doubled(series.last, banked):
            found.append(_doubtful(entry, TWICE))
            continue
        found.append(entry if state == calendar_links.FREE else
                     _doubtful(entry, "Может быть погашением долга или уже запланированным платежом"))
    return found


def salary(moves: list[Move], month: str, here: list[Claim]) -> list[dict]:
    """Прогноз зарплаты по зарплатным поступлениям. Запланированная на этот месяц второй раз не показывается."""
    pay = sorted((m for m in moves if _is_pay(m)), key=lambda m: m.day)
    # Выписка и журнал — разные ряды, даже если счёт в них назван одинаково.
    places = [(m.name.strip().casefold(), f"{m.account_id or m.account} {m.bank}", m.currency) for m in pay]
    last = dict(zip(places, pay, strict=True))
    known = [{"id": f"move:{n}", "kind": "income", "day": m.day.isoformat(), "title": m.name, "account": places[n][1],
              "currency": m.currency, "amount": str(m.amount), "category": "salary"} for n, m in enumerate(pay)]
    found = []
    items = [i for i in calendar_api.build_forecast(known, month, ledger.today())["incomes"]
             if i["category"] == "salary" and i["currency"]]  # один обычный срок без прошлых поступлений ничего не говорит
    lasts = {i["key"]: last[places[int(i["key"].rpartition(":")[2])]] for i in items}
    names = {(calendar_links.payer(m.name), m.currency) for m in lasts.values()}
    banked = [m for m in lasts.values() if m.bank]
    # Поступления по выписке, у которых есть свой прогноз, но слово «зарплата» нигде не сказано.
    unsaid = {(m.amount, m.currency, m.day) for s in recurring.find((m for m in moves if not _is_pay(m)), ledger.today())
              if s.bank and s.last.direction == "in" and not s.last.purpose for m in s.moves}
    for item in items:
        if item["status"] == "received":
            continue
        move = lasts[item["key"]]
        state = calendar_links.salary(move, here, sum(code == move.currency for _, code in names) == 1)
        twice = not move.bank and (calendar_links.doubled(move, banked) or (move.amount, move.currency, move.day) in unsaid)
        if state == calendar_links.COVERED:
            continue
        sure = confidence.of_series(item["sample_count"])
        entry = {
            "key": f"salary:{item['key']}:{item['day']}", "day": item["day"], "title": item["title"], "kind": "Зарплата",
            "direction": "in", "amount": item["max"], "min": item["min"], "max": item["max"], "currency": item["currency"],
            "estimate": True, "outside": False, "unconfirmed": False, "status": MISSED if item["status"] == "awaiting_evidence" else EXPECTED,
            "account": move.account, "account_id": move.account_id, "account_source": move.account_source,
            "due_start": item["start"], "due_end": item["end"],
            "category": move.category, "confidence": sure, "samples": item["sample_count"],
            "basis": f"Прогноз: обычный срок зарплаты {_ru(item['start'])} – {_ru(item['end'])}, "
                     f"сумма по прошлым поступлениям, их {item['sample_count']}" + confidence.said(sure)}
        why = (TWICE if twice else MOVED if item.get("moved") else "" if state == calendar_links.FREE
               else "Может быть уже запланирована или закончилась")
        found.append(_doubtful(entry, why) if why else entry)
    return found


async def _month(rows: list[dict], moves: list[Move], month: str) -> list[dict]:
    start, end = ledger.period(month)
    today = ledger.today()
    own = planned(rows, month) + await owed(start, end)
    if month < today.isoformat()[:7]:
        return own  # прошлый месяц не предсказывают
    here = [e["claim"] for e in own if e["day"][:7] == month and not e["outside"]]  # чужой план личного не закрывает
    return own + regular(moves, start, today, here, here + await calendar_links.standing(rows)) + salary(moves, month, here)


async def read(rows: list[dict], moves: list[Move], month: str) -> list[dict]:
    """Ожидаемое за месяц. В текущем месяце ещё и следующий: в последних числах впереди иначе пусто."""
    months = [month]
    if month == ledger.today().isoformat()[:7]:
        months.append(ledger.period(month)[1].isoformat()[:7])
    return await read_months(rows, moves, months)


async def read_months(rows: list[dict], moves: list[Move], months: list[str]) -> list[dict]:
    found = [entry for month in months for entry in await _month(rows, moves, month)]
    return sorted(({k: v for k, v in e.items() if k != "claim"} for e in found), key=lambda e: (e["day"], e["title"]))
