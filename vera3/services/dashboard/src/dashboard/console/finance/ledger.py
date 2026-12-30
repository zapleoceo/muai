"""Учёт по дате фактического движения. Все суммы передаются десятичными строками."""
from __future__ import annotations

from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from vera_shared.redact_view import redact_view

from dashboard.console.studio_team import state as st

STORE = "finance"
AUTOSTART = "finance_bank", "autopost_since"


DEBTS = ("payable", "receivable")
PLANS = (*DEBTS, "bill")
# Кроме трёхбуквенных кодов принимается только USDT: это счёт, а не любая четырёхбуквенная строка.
Currency = Annotated[str, Field(pattern=r"^(?:[A-Z]{3}|USDT)$")]
Amount = Annotated[Decimal, Field(gt=0, max_digits=23, decimal_places=8)]
Name = Annotated[str, Field(max_length=100)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    rev: int = Field(ge=0)
    kind: Literal["expense", "refund", "income", "transfer", "opening", "budget", "bill", "payable", "receivable", "unknown"]
    day: date
    amount: Amount
    currency: Currency
    title: str = Field(min_length=1, max_length=160)
    category: Name = ""
    account: Name = ""
    target: Name = ""
    target_amount: Amount | None = None
    target_currency: Currency | None = None
    settled: date | None = None
    archived: bool = False
    payer: Literal["self", "other", "unknown"] = "self"
    account_owner: Literal["self", "other", "unknown"] = "self"
    repeat: Literal["once", "monthly"] = "once"
    payments: dict[str, date] = Field(default_factory=dict)
    separate: bool = False
    recipient_code: str = Field(default="", max_length=64)
    remove_link: bool = False
    bank_code: str = Field(default="", max_length=64, description="Код или номер операции из выписки банка")
    card: str = Field(default="", pattern=r"^([0-9]{4})?$", description="Последние 4 цифры карты из выписки")

    @model_validator(mode="after")
    def check(self) -> Record:
        if self.recipient_code and (len(self.recipient_code) < 4 or self.remove_link):
            raise ValueError("Задайте один условный код получателя длиной от 4 знаков")
        if self.archived:
            # Предложение можно отклонить без заполнения обоих счетов.
            return self
        if self.kind == "unknown":
            raise ValueError("Выберите тип операции")
        if self.repeat == "monthly":
            if self.kind != "bill" or self.settled or self.day.year < 2 or self.day >= date(9999, 12, 1):
                raise ValueError("Для ежемесячного платежа укажите дату исполнения по месяцам")
            for month, paid in self.payments.items():
                if (len(month) != 7 or month < self.day.isoformat()[:7]
                        or period(month)[0].isoformat()[:7] != month or paid > today()):
                    raise ValueError("Некорректный месяц или дата исполнения")
        elif self.payments:
            raise ValueError("Разовый платёж не может иметь несколько дат исполнения")
        if self.kind == "budget" and (self.payer != "self" or self.account_owner != "self"):
            raise ValueError("Для бюджета доступны только личные записи")
        if self.kind == "transfer":
            if not self.account or not self.target:
                raise ValueError("Укажите оба счёта")
            self.target_currency = self.target_currency or self.currency
            if self.target_currency == self.currency:
                if self.target.casefold() == self.account.casefold():
                    raise ValueError("Для перевода нужны разные счета")
                if self.target_amount is not None and self.target_amount != self.amount:
                    raise ValueError("Комиссию учтите отдельным расходом")
                self.target_amount = self.amount
            elif not self.target_amount:
                raise ValueError("Укажите поступившую сумму во второй валюте")
        elif self.target or self.target_amount or self.target_currency:
            raise ValueError("Счёт назначения доступен только для перевода")
        if self.settled and (self.kind not in PLANS or self.settled > today()):
            raise ValueError("Укажите фактическую дату исполнения обязательства")
        if self.kind not in (*PLANS, "budget") and self.day > today():
            raise ValueError("Для будущего платежа создайте план")
        if self.kind == "opening" and not self.account:
            raise ValueError("Укажите название счёта")
        return self

    def clean(self) -> dict:
        data = self.model_dump(mode="json", exclude={"separate", "recipient_code", "remove_link", "bank_code", "card"})
        for name in ("account", "target", "title", "category"):
            data[name] = redact_view(data[name])
        return data


async def active_day() -> str:
    """До первого запуска сохраняем прежние правила подсчёта."""
    point = await st.find(*AUTOSTART)
    return (point or {}).get("day") or "9999-12-31"


async def provisional(body: dict) -> None:
    if "unknown" in (body.get("payer"), body.get("account_owner")) and body["day"] >= await active_day():
        body["provisional"] = True


def foreign(row: dict) -> bool:
    """Предварительно учитываем неизвестного владельца только у новых записей."""
    people = row.get("payer"), row.get("account_owner")
    return "other" in people or ("unknown" in people and not (row.get("auto_since") or row.get("provisional")))


def today() -> date:
    return datetime.now(st.TZ).date()


def period(month: str) -> tuple[date, date]:
    try:
        start = date.fromisoformat(f"{month}-01") if month else today().replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "Некорректный месяц") from exc
    if start.year < 2:
        raise HTTPException(422, "Некорректный месяц")
    return start, end


def validate_unique(record: Record, key: str, rows: list[dict]) -> None:
    if record.archived or record.kind not in ("budget", "opening"):
        return
    for other in rows:
        if (other["id"] == key or other["archived"] or record.kind != other["kind"]
                or other["currency"] != record.currency):
            continue
        if record.kind == "opening" and record.account.casefold() == other["account"].casefold():
            raise HTTPException(409, "Начальный остаток уже указан. Измените его в журнале")
        if (record.kind == "budget" and other["day"][:7] == record.day.isoformat()[:7]
                and other["category"].casefold() == record.category.casefold()):
            raise HTTPException(409, "Бюджет уже существует. Измените его в списке бюджетов")


def _month(day: date, offset: int = 0) -> str:
    year, index = divmod(day.year * 12 + day.month - 1 + offset, 12)
    return f"{year:04d}-{index+1:02d}"


def _occurrences(row: dict, start: date):
    """Вычисляем сроки, но не создаём проводки. День 31 возвращается после февраля."""
    if row.get("repeat") != "monthly":
        yield row
        return
    first = date.fromisoformat(row["day"])
    paid = row.get("payments", {})
    months = set(paid)
    if _month(start) >= _month(first):
        months.add(_month(start))
    # Помимо выбранного месяца показываем самый старый открытый срок.
    for offset in range(len(paid) + 1):
        candidate = _month(first, offset)
        if candidate not in paid:
            months.add(candidate)
            break
    for month in sorted(months):
        year, number = map(int, month.split("-"))
        due = date(year, number, min(first.day, monthrange(year, number)[1]))
        yield {**row, "day": due.isoformat(), "series_start": row["day"], "settled": paid.get(month)}


def posted(rows: list[dict], through: str) -> list[dict]:
    """Движения журнала по этот день: у ежемесячного платежа каждое исполнение отдельно."""
    return [
        {**row, "movement_day": actual, "origin": "ledger"}
        for record in rows if record.get("kind") and not record.get("archived") and not record.get("reopened")
        for row in _occurrences(record, date.fromisoformat(through))
        if row["kind"] not in ("budget", "opening") and (actual := moved_on(row)) and actual <= through
    ]


def moved_on(row: dict) -> str:
    """День фактического движения; у неисполненного плана пусто."""
    return row.get("movement_day") or (row.get("settled") if row["kind"] in PLANS else row["day"]) or ""


def ref(row: dict) -> str:
    """Ежемесячный платёж — одна запись на все месяцы, поэтому его исполнение различает ещё и день."""
    return f"{row['id']}@{moved_on(row)}" if row.get("repeat") == "monthly" else row["id"]


def _recurring(rows: list[dict], start: date) -> list[dict]:
    """Два соседних месяца с сопоставимой датой. Подсказка не меняет календарь."""
    groups = defaultdict(dict)
    scheduled = set()
    for row in rows:
        if row["archived"] or foreign(row) or not row.get("account"):
            continue
        key = (row["title"].casefold(), row["account"].casefold(), row["currency"], Decimal(row["amount"]))
        if row.get("repeat") == "monthly":
            scheduled.add(key)
        elif row["kind"] == "expense" and not row["title"].startswith("Расход · "):
            groups[key][row["day"][:7]] = row
    suggestions = []
    for key, charges in groups.items():
        current, previous = charges.get(_month(start)), charges.get(_month(start, -1))
        if key in scheduled or not current or not previous:
            continue
        day = date.fromisoformat(current["day"]).day
        if abs(day - date.fromisoformat(previous["day"]).day) <= 3:
            next_month = _month(start, 1)
            next_day = min(day, monthrange(*map(int, next_month.split("-")))[1])
            suggestions.append({"id": current["id"], "day": f"{next_month}-{next_day:02d}"})
    return suggestions


def dashboard(rows: list[dict], month: str, uncounted: frozenset[str] = frozenset()) -> dict:
    """Движения за месяц и остатки на его конец в исходных валютах. `uncounted` (`ref`) — видны, но в суммы не входят."""
    start, end = period(month)
    current = today()
    balances = defaultdict(Decimal)
    totals = defaultdict(lambda: defaultdict(Decimal))
    groups = defaultdict(lambda: defaultdict(Decimal))
    origins = defaultdict(lambda: defaultdict(Decimal))
    days = defaultdict(lambda: defaultdict(lambda: defaultdict(Decimal)))
    shown, pending, budgets, archived = [], [], [], []
    names: dict[str, str] = {}
    currencies = set()

    def post(account: str, currency: str, amount: Decimal) -> None:
        display = names.setdefault(account.casefold(), account)
        balances[currency, display] += amount

    history = defaultdict(lambda: defaultdict(lambda: defaultdict(Decimal)))
    months = [_month(start, offset) for offset in range(-5, 1)]
    limits = {}
    for r in (instance for row in rows for instance in _occurrences(row, start)):
        if r.get("reopened"):
            continue
        due = date.fromisoformat(r["day"])
        planned = r["kind"] in PLANS
        actual = date.fromisoformat(r["settled"]) if r.get("settled") else None
        day = actual if planned else due
        active = start <= due < end or (actual and start <= actual < end)
        if r["archived"]:
            if active:
                archived.append(r)
            continue
        cur, kind, amount = r["currency"], r["kind"], Decimal(r["amount"])
        currencies.add(cur)
        if r["target_currency"]:
            currencies.add(r["target_currency"])
        if active:
            shown.append(r)
        if ref(r) in uncounted:
            continue
        if foreign(r):  # неизвестный счёт считается: владельца о нём спросят (`own_accounts`)
            if planned and not actual:
                pending.append(r)
            continue
        if kind == "budget":
            if active:
                budgets.append(r)
                if not r["category"]:
                    limits[cur] = amount
            continue
        if planned and not actual:
            pending.append(r)
            continue
        if day is None or day >= end or day > current:
            continue
        sign = 1 if kind in ("income", "opening", "receivable", "refund") else -1
        post(r["account"], cur, sign * amount)
        if kind == "transfer":
            post(r["target"], r["target_currency"], Decimal(r["target_amount"]))
        bucket = "expense" if kind in ("bill", "refund") else kind
        if kind == "refund":
            amount = -amount
        if bucket in ("income", "expense") and _month(day) in months:
            history[cur][_month(day)][bucket] += amount
        if day < start or kind == "opening":
            continue
        totals[cur][bucket] += amount
        if bucket in ("income", "expense"):
            days[cur][day.isoformat()][bucket] += amount
        if bucket == "income":
            origins[cur][r.get("purpose") or r["title"]] += amount
        if bucket == "expense":
            groups[cur][r["category"].casefold()] += amount

    for item in budgets:
        group = item["category"].casefold()
        spent = groups[item["currency"]][group] if group else totals[item["currency"]]["expense"]
        item["spent"] = str(spent)
    summaries = {}
    for cur in sorted(currencies):
        v = totals[cur]
        summaries[cur] = {
            **{k: str(v[k]) for k in ("income", "expense", "transfer", *DEBTS)},
            "months": [{"month": m, "income": str(history[cur][m]["income"]),
                        "expense": str(history[cur][m]["expense"])} for m in months],
            "limit": str(limits[cur]) if cur in limits else None,
            "left": str(limits[cur] - v["expense"]) if cur in limits else None,
            "net": str(v["income"] - v["expense"]),
            "accounts": [{"account": account, "balance": str(b)}
                         for (c, account), b in balances.items() if c == cur],
            "origins": [{"name": name, "amount": str(value)}
                        for name, value in sorted(origins[cur].items(), key=lambda p: -p[1])],
            "categories": [{"category": k or "Без категории", "amount": str(a)}
                           for k, a in sorted(groups[cur].items(), key=lambda p: -p[1]) if a],
            "days": [{"day": d, "income": str(x["income"]), "expense": str(x["expense"])}
                     for d, x in sorted(days[cur].items())],
        }
    return {"month": start.isoformat()[:7], "today": current.isoformat(), "recurring": _recurring(rows, start),
            "summaries": summaries, "items": sorted(shown, key=lambda r: r["settled"] or r["day"], reverse=True),
            "pending": sorted(pending, key=lambda r: r["day"]), "archived": archived}
