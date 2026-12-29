"""Личная история владельца в Poster: депозит, заказы, дивиденды. Доступны только четыре метода чтения."""
from __future__ import annotations

import hashlib
import logging
import os
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
from vera_shared.finance.deposit_repo import (
    CHARGED,
    DIVIDEND,
    OP_TYPE,
    ORDER,
    TOPUP,
    Check,
)

from dashboard.console.finance.poster_owner import (
    BY_CLIENT,
    BY_ID,
    BY_MENTION,
    BY_PAYEE,
    is_only_payee,
)
from dashboard.console.studio_team import state as st

HOST = "https://joinposter.com/api/"
CLIENT = "clients.getClient"
CHECKS = "dash.getTransactions"
CASHFLOW = "finance.getTransactions"
ACCOUNTS = "finance.getAccounts"
READS = (CLIENT, CHECKS, CASHFLOW, ACCOUNTS)
CURRENCY = "VND"
FAILURES = (httpx.HTTPError, ValueError, KeyError, TypeError, ArithmeticError, OSError)
_TOKEN = re.compile(r"([0-9]+):[0-9a-fA-F]{32}")  # <номер аккаунта>:<секрет>, dev.joinposter.com, authApi
_STATES = {"1": "open", "3": "removed"}
_CLOSED = "2"
_REFUND = "2"  # print_fiscal: фискальный возврат
_PAID_FROM = {"1": "account", "2": "account", "3": "cash"}  # тип счёта кафе, finance.getAccounts
_CATEGORIES = {TOPUP: "TOPUP_CATEGORIES", DIVIDEND: "DIVIDEND_CATEGORIES"}
_TOPPED = re.compile(r"(.+) topped up the e-Wallet (?:in cash|with a card)")  # этот текст пишет сам Poster
# httpx пишет в журнал полный адрес запроса, а Poster принимает токен только в адресе.
logging.getLogger("httpx").setLevel(logging.WARNING)


class PosterError(ValueError):
    """Отказ Poster или ответ не про нашего клиента; хранится только код."""

    def __init__(self, code: int | None = None):
        super().__init__(f"Poster error {code}")
        self.code = code


def _env(name: str) -> str:
    return os.getenv("VERA_POSTER_" + name, "").strip()


def requested() -> bool:
    return any(_env(name) for name in ("TOKEN", "CLIENT_ID", "ACCOUNT"))


def configured() -> bool:
    """Токен выдан подтверждённому аккаунту, id клиента — число. Иначе чтения нет."""
    token = _TOKEN.fullmatch(_env("TOKEN"))
    return bool(token and token[1] == _env("ACCOUNT") and re.fullmatch(r"[1-9][0-9]*", _env("CLIENT_ID")))


def account_scope() -> str:
    if not configured():
        return ""
    return hashlib.sha256(f"poster:v1:{_env('ACCOUNT')}:{_env('CLIENT_ID')}".encode()).hexdigest()


def _minor(value: object) -> Decimal:
    """Суммы Poster — в сотых долях донга."""
    amount = Decimal(str(value)) / 100
    if not amount.is_finite():
        raise ValueError
    return amount


async def _request(method: str, **params: str | int) -> list[dict]:
    if method not in READS or not configured():
        raise PosterError
    async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
        answer = await client.get(HOST + method, params={**params, "token": _env("TOKEN")})
        answer.raise_for_status()
        body = answer.json()
    if "error" in body:
        error = body["error"]
        code = error.get("code") if isinstance(error, dict) else error
        raise PosterError(int(code) if str(code).isdigit() else None)
    if not isinstance(body["response"], list):
        raise PosterError
    return body["response"]


async def _query(method: str, **params: str | int) -> list[dict]:
    """Все строки ответа обязаны быть про нашего клиента, иначе ответ не принимается целиком."""
    rows = await _request(method, **params)
    if any(str(row["client_id"]) != _env("CLIENT_ID") for row in rows):
        raise PosterError
    return rows


async def _client() -> dict:
    rows = await _query(CLIENT, client_id=_env("CLIENT_ID"))
    if len(rows) != 1:
        raise PosterError
    return rows[0]


async def balance() -> Decimal:
    return _minor((await _client())["ewallet"])


def _check(row: dict) -> list[Check] | None:
    """Чек делится на списание с депозита и заказ, оплаченный иначе: вместе они дают сумму чека один раз.

    В ответах Poster payed_sum включает депозит, хотя документация описывает его как наличные плюс карта.
    None — списано больше, чем оплачено, или нет признака возврата: чек пропускается, прежние данные остаются.
    """
    number, status = str(int(row["transaction_id"])), str(row["status"])
    if status != _CLOSED:
        # Незнакомый статус ничего не говорит о списании: прежние данные остаются.
        return [Check(number, _STATES[status], op=op) for op in (OP_TYPE, ORDER)] if status in _STATES else None
    if (fiscal := row.get("print_fiscal")) is None:
        return None
    if str(fiscal) == _REFUND:
        return [Check(number, "refunded", op=op) for op in (OP_TYPE, ORDER)]
    paid = _minor(row["payed_ewallet"])
    total = _minor(row["payed_sum"])
    if not 0 <= paid <= total:
        return None
    at = datetime.fromtimestamp(int(row["date_close"]) / 1000, UTC)
    day = at.astimezone(st.TZ).date()
    method = "+".join(name for name in ("cash", "card") if _minor(row["payed_" + name])) or ("other" if total else "free")
    return [
        Check(number, CHARGED, at, day, paid, total) if paid else Check(number, "paid_otherwise"),
        Check(number, CHARGED, at, day, total - paid, total, ORDER, method) if total > paid or not paid
        else Check(number, "paid_from_deposit", op=ORDER),
    ]


def _closed(row: dict, start: date, end: date) -> tuple[date, date]:
    """Дни, за которые чек стоит запросить снова: день закрытия, а без него — всё окно."""
    try:
        day = datetime.fromtimestamp(int(row["date_close"]) / 1000, st.TZ).date()
    except FAILURES:
        return start, end
    return (day, day) if start <= day <= end else (start, end)


@dataclass
class Checks:
    """found — разобранное, clear — номера разобранных чеков, skipped — неразобранные и дни, где их искать."""

    found: list[Check] = field(default_factory=list)
    clear: set[str] = field(default_factory=set)
    skipped: dict[str, tuple[date, date]] = field(default_factory=dict)


async def checks(start: date, end: date) -> Checks:
    """Чеки за дни. Ответ приходит целиком: предела строк у метода нет, next_tr не нужен."""
    rows = await _query(CHECKS, type="clients", id=_env("CLIENT_ID"), status=0, timezone="client",
                        dateFrom=f"{start:%Y%m%d}", dateTo=f"{end:%Y%m%d}")
    result = Checks()
    for row in rows:
        number = str(row.get("transaction_id"))
        try:
            part = _check(row)
        except FAILURES:
            part = None  # одна непонятная строка не останавливает остальные
        if part is None:
            result.skipped[number] = _closed(row, start, end)
        else:
            result.clear.add(number)
            result.found += part
    return result


@dataclass
class Cashflow:
    """Операции кафе, которые касаются владельца. seen — номера ответа по (тип, категория), unclear — неразобранные."""

    found: list[Check] = field(default_factory=list)
    seen: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    unclear: set[str] = field(default_factory=set)


def _ids(name: str) -> set[str]:
    return set(re.findall(r"[0-9]+", _env(name)))


def reads(op: str) -> bool:
    return bool(_ids(_CATEGORIES[op]))


def coverage_stream() -> str:
    return "cashflow:" + ",".join(sorted(_ids("TOPUP_CATEGORIES")))


def cashflow_enabled() -> bool:
    return any(map(reads, _CATEGORIES))


def _spaced(value: object) -> str:
    return " ".join(str(value or "").split())


def _payees() -> list[str]:
    """Как кафе пишет имя владельца, через |."""
    return sorted({plain for text in _env("PAYEE").split("|") if (plain := _spaced(text).casefold())})


def _reason(op: str, comment: str, client: tuple[str, str]) -> str | None:
    """Чем операция похожа на операцию владельца. Поля клиента в ответе нет, поэтому судим по комментарию."""
    name = " ".join(filter(None, client))
    if op == TOPUP and (topped := _TOPPED.fullmatch(comment)):
        if topped[1] != name:
            return None
        return BY_CLIENT if all(client) else BY_MENTION
    plain, payees = comment.casefold(), _payees()
    if (op == DIVIDEND and all(client) and name.casefold() in payees
            and is_only_payee(comment, name.casefold())):
        return BY_PAYEE
    named = "|".join(map(re.escape, payees))
    return BY_MENTION if named and re.search(rf"(?<!\w)(?:{named})(?!\w)", plain) else None


def _operation(op: str, category: str, row: dict, client: tuple[str, str], account: str | None, old: Mapping | None,
               asked: bool) -> Check | None:
    number, comment = str(int(row["transaction_id"])), _spaced(row["comment"])
    # Хеш вместо текста: по нему видно, что комментарий не меняли, а чужие слова не сохраняются.
    digest = hashlib.sha256(comment.encode()).hexdigest()
    reason = _reason(op, comment, client)
    if reason is None and old and old["comment"] == digest:
        # Имя сменили в карточке клиента, сама операция прежняя. Получатель, которого убрали из настройки, уже не он.
        reason = BY_MENTION if old["proof"] in ("payee", "sole_payee", BY_PAYEE) else old["proof"]
    if reason is None and asked:
        reason = BY_ID
    if reason is None:
        return Check(number, "removed", op=op) if old else None
    if str(row["delete"]) == "1":
        return Check(number, "removed", op=op)
    at, amount = datetime.fromisoformat(row["date"]).replace(tzinfo=st.TZ), _minor(row["amount"])
    return Check(number, CHARGED, at.astimezone(UTC), at.date(), -amount if op == DIVIDEND else amount, None, op,
                 account, reason, category, digest)


async def cashflow(start: date, end: date, stored: Mapping[str, Mapping[str, Mapping]],
                   asked: Collection[tuple[str, str]]) -> Cashflow:
    """Метод отдаёт операции всего кафе: чужие строки остаются только в памяти этого вызова.

    asked — операции, которые владелец уже признал своими: их видно, даже если комментарий теперь о другом.
    """
    me = await _client()
    client = _spaced(me["firstname"]), _spaced(me["lastname"])
    paid_from = {str(a["account_id"]): _PAID_FROM.get(str(a["type"])) for a in await _request(ACCOUNTS)}
    result = Cashflow()
    for op, setting in _CATEGORIES.items():
        for category in sorted(_ids(setting)):
            seen = result.seen[op, category] = set()
            for row in await _request(CASHFLOW, category_id=category, timezone="client",
                                      dateFrom=f"{start:%Y%m%d}", dateTo=f"{end:%Y%m%d}"):
                if str(row["category_id"]) != category:
                    continue  # Poster добавляет в ответ и подкатегории
                try:
                    number = str(int(row["transaction_id"]))
                    seen.add(number)
                    check = _operation(op, category, row, client, paid_from.get(str(row["account_id"])),
                                       stored.get(op, {}).get(number), number in _ids("CANDIDATES") or (op, number) in asked)
                except FAILURES:
                    result.unclear.add(str(row.get("transaction_id")))
                    continue
                if check:
                    result.found.append(check)
    return result
