"""Daily balances by account. A closing snapshot is not a ledger posting."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.redact_view import redact_view

from dashboard.console.finance import (
    account_identity,
    balances_carry,
    ledger,
    same_purchase,
)
from dashboard.console.studio_team import finance_read as fr
from dashboard.console.studio_team import state as st

STORE = "finance_balances"
BYBIT_CARD_CHANNEL = "Bybit Card"
Account = Annotated[str, Field(min_length=1, max_length=100)]
Exclusions = Callable[["Selection", dict], Awaitable[list[str]]]


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    month: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}$")
    currency: ledger.Currency
    rev: int = Field(ge=0)


class Selection(Change):
    excluded: list[Account]


class Color(Change):
    """Цвет счёта на графике; хранится на сервере, поэтому одинаков в любом браузере. null — вернуть цвет по умолчанию."""
    account: Account
    color: str | None = Field(pattern=r"^#[0-9a-fA-F]{6}$")


class Shown(Change):
    """Показан ли счёт на графике (отдельно от `excluded`: скрытый счёт остаётся в итоге)."""
    account: Account
    shown: bool


class Snapshot(Change):
    account: Account
    day: date
    balance: Decimal = Field(max_digits=23, decimal_places=8, allow_inf_nan=False)


@dataclass
class AccountDays:
    name: str
    opening: dict[date, Decimal] = field(default_factory=dict)
    times: dict[str, str] = field(default_factory=dict)
    approximate: set[date] = field(default_factory=set)
    closing: dict[date, Decimal | None] = field(default_factory=dict)
    movements: dict[date, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    unresolved: set[date] = field(default_factory=set)
    ambiguous_snapshot: bool = False
    source: str | None = None

    def series(self, days: list[date], excluded: bool, confirmed: bool = False, *, latest: bool = False) -> dict:
        anchors = self.opening.keys() | self.closing.keys()
        current = None
        values = []
        estimated = []
        uncertain = False
        last_known: Decimal | None = None
        last_known_day: date | None = None
        as_of = []
        requested = set(days)
        points_only = confirmed and self.name.strip().casefold() == "bidv"
        changes = anchors | self.movements.keys() | self.unresolved
        through = max(changes, default=date.min)
        for day in sorted(requested | changes):
            if day in self.opening:
                current = self.opening[day]
                uncertain = False
            if current is not None:
                current += self.movements.get(day, Decimal(0))
            if day in self.unresolved:
                current = None
            if day in self.closing:
                current = self.closing[day]
                uncertain = day in self.approximate
            if points_only:
                value = self.closing.get(day) if day not in self.approximate else None
            else:
                value = None if confirmed and day > through else current
            if latest and value is not None and not uncertain:
                last_known, last_known_day = value, day
            if day in requested:
                estimated.append(uncertain)
                values.append(format(value, "f") if value is not None else None)
                if latest:
                    as_of.append({"value": format(last_known, "f") if last_known is not None else None,
                                  "day": last_known_day.isoformat() if last_known_day else None})
        return {"account": self.name, "excluded": excluded, "values": values,
                "estimated": estimated, "observed_at": self.times, "anchors": [d.isoformat() for d in sorted(anchors)],
                **({"latest_confirmed": format(last_known, "f") if last_known is not None else None,
                   "latest_confirmed_day": last_known_day.isoformat() if last_known_day else None,
                   "confirmed_as_of": as_of} if latest else {})}


def _total(accounts: list[dict], index: int) -> str | None:
    if any(a["estimated"][index] for a in accounts if not a["excluded"]):
        return None
    items = [a["values"][index] for a in accounts if not a["excluded"]]
    if not items or None in items:
        return None
    return format(sum(Decimal(v) for v in items), "f")


def _runs(values: list[str | None], estimated: list[bool]) -> list[dict]:
    """Contiguous known values. A missing day always breaks the line; nothing is interpolated."""
    runs: list[dict] = []
    for i, value in enumerate(values):
        flag = bool(estimated[i])
        if value is None:
            continue
        last = runs[-1] if runs else None
        if last and last["start"] + len(last["values"]) == i and last["estimated"] == flag:
            last["values"].append(value)
        else:
            runs.append({"start": i, "values": [value], "estimated": flag})
    return runs


def lines(group: dict) -> dict:
    """Line series of one currency: one per account plus the personal total of included accounts."""
    accounts = [{"account": a["account"], "in_total": not a["excluded"], "color": a.get("color"),
                 "hidden": a.get("hidden", False), "runs": _runs(a["values"], a["estimated"])}
                for a in group["accounts"]]
    totals = group["totals"]
    return {"accounts": accounts, "total": _runs(totals, group.get("carried") or [False] * len(totals))}


def timeline(rows: list[dict], settings: list[dict], month: str, *,
             bounds: tuple[date, date] | None = None, confirmed: bool = False, uncounted: frozenset[str] = frozenset(),
             latest: bool = False, identities: account_identity.Index | None = None) -> dict:
    start, end = bounds or ledger.period(month)
    today = ledger.today()
    end = min(end, today + timedelta(days=1))
    days = [start + timedelta(days=n) for n in range((end-start).days)]
    groups: dict[str, dict[str, AccountDays]] = defaultdict(dict)

    def account(currency: str, name: str, ident: str | None = None) -> AccountDays:
        label = name or "Без счёта"
        return groups[currency].setdefault(ident or label.casefold(), AccountDays(label))

    def side(entry: dict, field: str, currency: str, name: str, day: date) -> AccountDays | None:
        if identities is None:
            return account(currency, name)
        owner = entry.get("account_owner") or "self"
        if field == "account" and name != entry["account"]:
            ident = identities.resolve_name(owner, currency, name)
        else:
            ident = identities.resolve(entry, field, owner, currency, name)
        if ident is not None:
            return account(currency, name, ident)
        for candidate in identities.candidates(owner, currency, name):
            account(currency, name, candidate).unresolved.add(day)
        return None

    for row in rows:
        if row.get("archived") or row.get("reopened") or row["kind"] == "budget":
            continue
        if ledger.foreign(row):
            continue
        for entry in ledger._occurrences(row, start):
            kind = entry["kind"]
            actual = entry.get("settled") if kind in ledger.PLANS else entry["day"]
            if not actual or (day := date.fromisoformat(actual)) >= end or uncounted and ledger.ref(entry) in uncounted:
                continue
            name = entry["account"]
            if (name.casefold() == BYBIT_CARD_CHANNEL.casefold()
                    and entry.get("source") == BYBIT_CARD_CHANNEL
                    and entry.get("id", "").startswith("bybit-")
                    and entry["currency"] == "USD"
                    and kind in ("expense", "refund")):
                name = "Bybit"
            source = side(entry, "account", entry["currency"], name, day)
            amount = Decimal(entry["amount"])
            if kind == "opening":
                if source is not None:
                    source.opening[day] = amount
                continue
            if source is not None:
                source.movements[day] += amount if kind in ("income", "refund", "receivable") else -amount
            if kind == "transfer":
                target = side(entry, "target", entry["target_currency"], entry["target"], day)
                if target is not None:
                    target.movements[day] += Decimal(entry["target_amount"])

    docs = {doc["id"]: doc for doc in settings}
    for cur, doc in docs.items():
        for point in doc.get("snapshots", []):
            day = date.fromisoformat(point["day"])
            if day < end:
                name = point["account"]
                ident = None
                source = None
                if identities is not None:
                    if point.get("account_owner") not in (None, "self"):
                        continue
                    observation = account_identity.snapshot_row(point, cur)
                    ident = identities.resolve(observation, "account", "self", cur, name)
                    source = observation.get("account_source") if observation.get("account_id") else None
                    if ident is None:
                        for candidate in identities.candidates("self", cur, name):
                            account(cur, name, candidate).ambiguous_snapshot = True
                        continue
                centre = account(cur, name, ident)
                if source:
                    centre.source = source
                centre.closing[day] = None if point["balance"] is None else Decimal(point["balance"])
                if point.get("estimated"):
                    centre.approximate.add(day)
                if day >= start and point.get("observed_at"):
                    centre.times[day.isoformat()] = point["observed_at"]

    currencies = {}
    for cur in sorted(docs.keys() | groups.keys()):
        config = docs.get(cur, {})
        excluded = set(config.get("excluded", []))
        colors = config.get("colors", {})
        accounts = []
        for key, a in sorted(groups[cur].items(), key=lambda pair: (pair[1].name.casefold(), pair[0])):
            label = a.name.casefold()
            item = a.series(days, key in excluded or label in excluded, confirmed, latest=latest)
            item["color"] = colors.get(label)
            item["hidden"] = bool({key, label} & set(config.get("hidden", [])))
            if identities is not None:
                item["account_id"] = key
                item["ambiguous_snapshot"] = a.ambiguous_snapshot
                item["account_source"] = a.source
            accounts.append(item)
        summed = [balances_carry.forward(a) for a in accounts] if confirmed else accounts
        currencies[cur] = {"accounts": accounts, "rev": config.get("rev", 0),
                           "totals": [_total(summed, i) for i in range(len(days))],
                           "carried": balances_carry.flags(summed, len(days)) if confirmed else []}
    return {"month": start.isoformat()[:7], "today": today.isoformat(),
            "days": [d.isoformat() for d in days], "currencies": currencies}


async def read(month: str, rows=fr.rows) -> dict:
    book = await rows(ledger.STORE)
    settings = await st.rows(STORE)
    identities = account_identity.Index([*book, *account_identity.keyed_snapshots(settings, ledger.today().isoformat())])
    return timeline(book, settings, month, identities=identities,
                    uncounted=same_purchase.uncounted(book, await same_purchase.known(book)))


async def _as_sent(change: Selection, state: dict) -> list[str]:
    return sorted(set(change.excluded))


async def save(change: Selection | Snapshot | Color | Shown, exclusions: Exclusions = _as_sent) -> dict:
    """`exclusions` даёт маршрут: сверка счетов читает весь обзор, а его служба синхронизации не загружает."""
    async with st.atomic():
        state = await st.find(STORE, change.currency) or {}
        style = isinstance(change, Color | Shown)  # оформление графика не конфликтует с остатками: версия не нужна
        if not style and state.get("rev", 0) != change.rev:
            raise HTTPException(409, "Остатки изменились. Обновите страницу")
        start, end = ledger.period(change.month)
        if isinstance(change, Color | Shown):
            # Оформление графика: имя счёта не обязано быть в выбранном месяце (график охватывает всю историю).
            key = change.account.casefold()
            if isinstance(change, Color):
                colors = dict(state.get("colors", {}))
                if change.color:
                    colors[key] = change.color.lower()
                else:
                    colors.pop(key, None)
                state["colors"] = colors
            else:
                state["hidden"] = sorted(set(state.get("hidden", [])) - {key} | (set() if change.shown else {key}))
        elif isinstance(change, Snapshot):
            if not start <= change.day < end or change.day > ledger.today():
                raise HTTPException(422, "Укажите прошедший или текущий день выбранного месяца")
            name = redact_view(change.account)
            if not name or name != change.account:
                raise HTTPException(422, "Укажите название счёта без реквизитов")
            day = change.day.isoformat()
            points = [p for p in state.get("snapshots", [])
                      if (p["account"].casefold(), p["day"]) != (name.casefold(), day)]
            points.append({"account": name, "day": day, "balance": format(change.balance, "f")})
            state["snapshots"] = points
        else:
            state["excluded"] = await exclusions(change, state)
        await st.edit(STORE, change.currency, state.get("rev", 0) if style else change.rev, state)
        return await read(change.month, st.rows)
