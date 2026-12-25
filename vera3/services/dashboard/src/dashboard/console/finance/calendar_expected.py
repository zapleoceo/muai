"""Что впереди: планы и долги владельца, обязательства, регулярные операции и зарплата. Каждая строка говорит, на чём основана."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from vera_shared.finance import obligations

from dashboard.console.finance import (
    calendar_api,
    calendar_links,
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
Taken = set[tuple[str, str, str]]  # что владелец запланировал сам: имя, валюта, направление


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
            "currency": row["currency"], "estimate": False, "outside": outside, "unconfirmed": False, "pays": True,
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
        found.append({
            "key": f"owed:{item['id']}", "day": str(day), "title": item["title"], "kind": "Обязательство",
            "direction": "in" if item["direction"] == "owed_to_me" else "out",
            "amount": None if item["amount"] is None else _plain(Decimal(str(item["amount"]))), "min": None, "max": None,
            "currency": item["currency"], "estimate": bool(item["amount_is_estimate"]), "outside": False, "unconfirmed": False,
            "pays": item["kind"] in ("salary", "other"),
            "status": OVERDUE if str(day) < today.isoformat() else EXPECTED,
            "basis": "Ваше обязательство" + (f", срок плавающий: {item['due_text']}" if item["floating"] else "")})
    return found


def _doubtful(entry: dict, why: str) -> dict:
    """Возможный повтор уже запланированного: виден отдельно, в итоги не входит."""
    return {**entry, "kind": DOUBT, "unconfirmed": True, "basis": f"{entry['basis']}. {why}, в итоги не входит"}


def _regular(series: Series, due: date, today: date) -> dict:
    last, recent = series.last, [m.amount for m in series.moves[-3:]]
    what = "списаний" if last.direction == "out" else "поступлений"
    dates = ", ".join(_ru(m.day) for m in series.moves[-3:])
    return {
        "key": f"regular:{recurring.key(last.name)}:{last.currency}:{last.direction}:{last.purpose}:{due}", "day": due.isoformat(),
        "title": last.name, "kind": "Регулярный платёж" if last.direction == "out" else "Регулярный доход",
        "direction": last.direction, "amount": _plain(last.amount), "min": _plain(min(recent)), "max": _plain(max(recent)),
        "currency": last.currency, "estimate": True, "outside": False, "unconfirmed": False, "account": last.account,
        "status": MISSED if due < today else EXPECTED,
        "basis": f"Прогноз: {what} примерно раз в месяц подряд {len(series.moves)}, последние {dates}"}


def _is_pay(move: Move) -> bool:
    return move.direction == "in" and move.purpose == purpose.SALARY


def regular(moves: list[Move], start: date, today: date, taken: Taken, claims: list[Claim]) -> list[dict]:
    """Прогноз по рядам. Запланированное и погашение обязательства второй раз не показываются, сомнительное отмечено."""
    mixed, found = calendar_links.divided(moves), []
    for series in recurring.find((m for m in moves if not _is_pay(m)), today):
        last, due = series.last, series.due(start)
        state = calendar_links.standing(last, claims, mixed)
        if not due or state == calendar_links.COVERED or (recurring.key(last.name), last.currency, last.direction) in taken:
            continue
        entry = _regular(series, due, today)
        found.append(entry if state == calendar_links.FREE else
                     _doubtful(entry, "Может быть погашением долга или уже запланированным платежом"))
    return found


def _employer(name: str) -> str:
    """Кто платит, без слова «зарплата»; пусто, если назвали только её."""
    return recurring.key(purpose.PAY.sub(" ", name))


def _planned_pay(title: str, currency: str | None, taken: Taken) -> bool:
    """Владелец сам запланировал эту зарплату: «ACME», «Зарплата ACME» или просто «Зарплата»."""
    who = _employer(title)
    return any(side == "in" and currency in (None, code) and (
        _employer(name) == who if not purpose.PAY.search(name) else not who or _employer(name) in ("", who)) for name, code, side in taken)


def salary(moves: list[Move], month: str, taken: Taken, claims: list[Claim]) -> list[dict]:
    """Прогноз зарплаты по зарплатным поступлениям. Запланированная владельцем второй раз не показывается."""
    pay = [m for m in moves if _is_pay(m)]
    plans: Taken = {(recurring.key(c.title), c.currency, c.direction) for c in claims if c.pays}
    known = [{"id": f"move:{n}", "kind": "income", "day": m.day.isoformat(), "title": m.name, "account": m.account,
              "currency": m.currency, "amount": str(m.amount), "category": "salary"}
             for n, m in enumerate(pay) if not m.linked]
    found = []
    for item in calendar_api.build_forecast(known, month, ledger.today())["incomes"]:
        if item["category"] != "salary" or item["status"] == "received" or _planned_pay(item["title"], item["currency"], taken):
            continue
        count = item["sample_count"]
        doubt = _planned_pay(item["title"], None, plans)
        if item["currency"] is None and (doubt or any(m.linked for m in pay)):
            continue  # зарплату уже ведёт обязательство или план
        if item["status"] == "awaiting_evidence" and not count:
            continue  # ни одного прошлого поступления: ждать было нечего, тревоги нет
        entry = {
            "key": f"salary:{item['key']}:{item['day']}", "day": item["day"], "title": item["title"], "kind": "Зарплата",
            "direction": "in", "amount": item["max"], "min": item["min"], "max": item["max"], "currency": item["currency"],
            "estimate": True, "outside": False, "unconfirmed": False, "status": MISSED if item["status"] == "awaiting_evidence" else EXPECTED,
            "basis": f"Прогноз: обычный срок зарплаты {_ru(item['start'])} – {_ru(item['end'])}, " + (
                f"сумма по прошлым поступлениям, их {count}" if count else "прошлых поступлений не найдено, сумма неизвестна")}
        found.append(_doubtful(entry, "Похожая зарплата уже запланирована") if doubt else entry)
    return found


async def _month(rows: list[dict], moves: list[Move], month: str) -> list[dict]:
    start, end = ledger.period(month)
    today = ledger.today()
    own = planned(rows, month) + await owed(start, end)
    if month < today.isoformat()[:7]:
        return own  # прошлый месяц не предсказывают
    here = calendar_links.planned(e for e in own if e["day"][:7] == month)
    debts = await calendar_links.claims(rows)

    def names(entries: list[Claim]) -> Taken:
        return {(recurring.key(c.title), c.currency, c.direction) for c in entries}

    return (own + regular(moves, start, today, names(here), here + debts)
            + salary(moves, month, names([c for c in here if c.pays]), here + [c for c in debts if c.standing]))


async def read(rows: list[dict], moves: list[Move], month: str) -> list[dict]:
    """Ожидаемое за месяц. В текущем месяце ещё и следующий: в последних числах впереди иначе пусто."""
    found = await _month(rows, moves, month)
    if month == ledger.today().isoformat()[:7]:
        found += await _month(rows, moves, ledger.period(month)[1].isoformat()[:7])
    return sorted(found, key=lambda e: (e["day"], e["title"]))
