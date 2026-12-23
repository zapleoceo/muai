"""Личная история владельца в Poster: депозит, заказы, дивиденды. Доступны только четыре метода чтения."""
from __future__ import annotations

import hashlib
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

import httpx
from vera_shared.finance.deposit_repo import (
    CHARGED,
    DIVIDEND,
    OP_TYPE,
    ORDER,
    TOPUP,
    Check,
)

from dashboard.console.studio_team import state as st

HOST = "https://joinposter.com/api/"
CLIENT = "clients.getClient"
CHECKS = "dash.getTransactions"
CASHFLOW = "finance.getTransactions"
ACCOUNTS = "finance.getAccounts"
READS = (CLIENT, CHECKS, CASHFLOW, ACCOUNTS)
CURRENCY = "VND"
FAILURES = (httpx.HTTPError, ValueError, KeyError, TypeError, InvalidOperation)
_TOKEN = re.compile(r"([0-9]+):[0-9a-fA-F]{32}")  # <номер аккаунта>:<секрет>, dev.joinposter.com, authApi
_STATES = {"1": "open", "3": "removed"}
_CLOSED = "2"
_REFUND = "2"  # print_fiscal: фискальный возврат
_PAID_FROM = {"1": "account", "2": "account", "3": "cash"}  # тип счёта кафе, finance.getAccounts
_CATEGORIES = {TOPUP: "TOPUP_CATEGORIES", DIVIDEND: "DIVIDEND_CATEGORIES"}
BY_CLIENT, BY_PAYEE, BY_ID = "client", "payee", "confirmed"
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
        return [Check(number, _STATES[status], op=op) for op in (OP_TYPE, ORDER)] if status in _STATES else []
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


async def checks(start: date, end: date) -> tuple[list[Check], set[str]]:
    """Чеки за дни и номера пропущенных. Ответ приходит целиком: предела строк у метода нет, next_tr не нужен."""
    rows = await _query(CHECKS, type="clients", id=_env("CLIENT_ID"), status=0, timezone="client",
                        dateFrom=f"{start:%Y%m%d}", dateTo=f"{end:%Y%m%d}")
    found, skipped = [], set()
    for row in rows:
        if (part := _check(row)) is None:
            skipped.add(str(int(row["transaction_id"])))
        else:
            found += part
    return found, skipped


@dataclass
class Cashflow:
    """Доказанные операции владельца. seen — номера ответа по (тип, категория), unconfirmed — сколько записей лишь упоминают имя."""

    found: list[Check] = field(default_factory=list)
    seen: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    unconfirmed: int = 0


def _ids(name: str) -> set[str]:
    return set(re.findall(r"[0-9]+", _env(name)))


def _spaced(value: object) -> str:
    return " ".join(str(value or "").split())


def _plain(value: object) -> str:
    return _spaced(value).casefold()


def _digest(comment: str) -> str:
    return hashlib.sha256(comment.encode()).hexdigest()


def _payees() -> list[str]:
    """Точные комментарии выплат владельцу, через |: кафе пишет одно имя по-разному."""
    return sorted({plain for text in _env("PAYEE").split("|") if (plain := _plain(text))})


def cashflow_enabled() -> bool:
    return any(_ids(name) for name in _CATEGORIES.values())


def _proof(op: str, number: str, comment: str, client: str, known: Mapping[str, str | None]) -> str | None:
    """У операций кафе нет поля клиента: подходит только точный текст или номер, подтверждённый владельцем.

    known — хеши комментариев уже признанных пополнений: имя в карточке могли сменить, а комментарий остался прежним.
    """
    if number in _ids("CONFIRMED"):
        return BY_ID
    if op == DIVIDEND:
        return BY_PAYEE if _plain(comment) in _payees() else None
    # Текст пишет сам Poster, имя — из карточки клиента, с учётом регистра.
    own = client and comment in {f"{client} topped up the e-Wallet {how}" for how in ("in cash", "with a card")}
    return BY_CLIENT if own or known.get(number) == _digest(comment) else None


async def cashflow(start: date, end: date, known: Mapping[str, str | None]) -> Cashflow:
    """Метод отдаёт операции всего кафе: чужие строки остаются только в памяти этого вызова."""
    me = await _client()
    client = _spaced(f"{me['firstname'] or ''} {me['lastname'] or ''}")
    paid_from = {str(a["account_id"]): _PAID_FROM.get(str(a["type"])) for a in await _request(ACCOUNTS)}
    named = "|".join(map(re.escape, _payees()))
    result = Cashflow()
    for op, setting in _CATEGORIES.items():
        for category in sorted(_ids(setting)):
            seen = result.seen[op, category] = set()
            for row in await _request(CASHFLOW, category_id=category, timezone="client",
                                      dateFrom=f"{start:%Y%m%d}", dateTo=f"{end:%Y%m%d}"):
                if str(row["category_id"]) != category:
                    continue  # Poster добавляет в ответ и подкатегории
                number, comment = str(int(row["transaction_id"])), _spaced(row["comment"])
                seen.add(number)
                proof = _proof(op, number, comment, client, known)
                if proof is None:
                    result.unconfirmed += bool(named and re.search(rf"(?<!\w)(?:{named})(?!\w)", comment.casefold()))
                elif str(row["delete"]) == "1":
                    result.found.append(Check(number, "removed", op=op))
                else:
                    at = datetime.fromisoformat(row["date"]).replace(tzinfo=st.TZ)
                    amount = _minor(row["amount"])
                    result.found.append(Check(number, CHARGED, at.astimezone(UTC), at.date(),
                                              -amount if op == DIVIDEND else amount, None, op,
                                              paid_from.get(str(row["account_id"])), proof, category,
                                              _digest(comment) if proof == BY_CLIENT else None))
    return result
