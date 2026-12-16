"""Учёт по дате фактического движения. Все суммы передаются десятичными строками."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from vera_shared.redact_view import redact_view

from dashboard.console.studio_team import state as st

STORE = "finance"
DEBTS = ("payable", "receivable")
PLANS = (*DEBTS, "bill")
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
Amount = Annotated[Decimal, Field(gt=0, max_digits=23, decimal_places=8)]
Name = Annotated[str, Field(max_length=100)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    rev: int = Field(ge=0)
    kind: Literal["expense", "income", "transfer", "opening", "budget", "bill", "payable", "receivable"]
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

    @model_validator(mode="after")
    def check(self) -> Record:
        if self.archived:
            # Предложение можно отклонить без заполнения обоих счетов.
            return self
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
        data = self.model_dump(mode="json")
        for name in ("account", "target", "title", "category"):
            data[name] = redact_view(data[name])
        return data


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


def dashboard(rows: list[dict], month: str) -> dict:
    """Движения за месяц и остатки на его конец в исходных валютах."""
    start, end = period(month)
    current = today()
    balances = defaultdict(Decimal)
    totals = defaultdict(lambda: defaultdict(Decimal))
    groups = defaultdict(lambda: defaultdict(Decimal))
    days = defaultdict(lambda: defaultdict(lambda: defaultdict(Decimal)))
    shown, pending, budgets, archived = [], [], [], []
    names: dict[str, str] = {}
    currencies = set()

    def post(account: str, currency: str, amount: Decimal) -> None:
        display = names.setdefault(account.casefold(), account)
        balances[currency, display] += amount

    for r in rows:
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
        if kind == "budget":
            if active:
                budgets.append(r)
            continue
        if planned and not actual:
            pending.append(r)
            continue
        if day is None or day >= end or day > current:
            continue
        sign = 1 if kind in ("income", "opening", "receivable") else -1
        post(r["account"], cur, sign * amount)
        if kind == "transfer":
            post(r["target"], r["target_currency"], Decimal(r["target_amount"]))
        if day < start or kind == "opening":
            continue
        bucket = "expense" if kind == "bill" else kind
        totals[cur][bucket] += amount
        if bucket in ("income", "expense"):
            days[cur][day.isoformat()][bucket] += amount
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
            "net": str(v["income"] - v["expense"]),
            "accounts": [{"account": account, "balance": str(b)}
                         for (c, account), b in balances.items() if c == cur],
            "categories": [{"category": k or "Без категории", "amount": str(a)}
                           for k, a in sorted(groups[cur].items(), key=lambda p: -p[1]) if a],
            "days": [{"day": d, "income": str(x["income"]), "expense": str(x["expense"])}
                     for d, x in sorted(days[cur].items())],
        }
    return {"month": start.isoformat()[:7], "today": current.isoformat(),
            "summaries": summaries, "items": sorted(shown, key=lambda r: r["settled"] or r["day"], reverse=True),
            "pending": sorted(pending, key=lambda r: r["day"]), "archived": archived}
