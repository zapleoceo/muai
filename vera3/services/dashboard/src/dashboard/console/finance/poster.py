"""Личный депозит владельца в Poster: остаток и чеки одного клиента. Только два метода чтения."""
from __future__ import annotations

import hashlib
import logging
import os
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

import httpx
from vera_shared.finance.repo import Operation

from dashboard.console.studio_team import state as st

HOST = "https://joinposter.com/api/"
CLIENT = "clients.getClient"
CHECKS = "dash.getTransactions"
CLOSED = "2"
CURRENCY = "VND"
FAILURES = (httpx.HTTPError, ValueError, KeyError, TypeError, InvalidOperation)
# httpx пишет в журнал полный адрес запроса, а Poster принимает токен только в адресе.
logging.getLogger("httpx").setLevel(logging.WARNING)


class PosterError(ValueError):
    """Poster ответил ошибкой; хранится только её код."""

    def __init__(self, code: int | None):
        super().__init__(f"Poster error {code}")
        self.code = code


def _options() -> tuple[str, str]:
    return os.getenv("VERA_POSTER_TOKEN", "").strip(), os.getenv("VERA_POSTER_CLIENT_ID", "").strip()


def configured() -> bool:
    return all(_options())


def account_scope() -> str:
    return hashlib.sha256(("poster:v1:" + _options()[1]).encode()).hexdigest() if configured() else ""


def account_refs() -> set[str]:
    return {"poster:" + account_scope()} if configured() else set()


def _minor(value: object) -> Decimal:
    """Суммы Poster — в сотых долях донга."""
    amount = Decimal(str(value)) / 100
    if not amount.is_finite():
        raise ValueError
    return amount


async def _query(method: str, **params: str | int) -> list[dict]:
    async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
        answer = await client.get(HOST + method, params={**params, "token": _options()[0]})
        answer.raise_for_status()
        body = answer.json()
    if "error" in body:
        error = body["error"]
        code = error.get("code") if isinstance(error, dict) else error
        raise PosterError(int(code) if str(code).isdigit() else None)
    rows = body["response"]
    if not isinstance(rows, list):
        raise TypeError
    return rows


async def balance() -> Decimal:
    client_id = _options()[1]
    for row in await _query(CLIENT, client_id=client_id):
        if str(row["client_id"]) == client_id:
            return _minor(row["ewallet"])
    raise PosterError(None)


def _charge(row: dict) -> Operation | None:
    paid = _minor(row["payed_ewallet"]) if str(row["status"]) == CLOSED else Decimal(0)
    if paid <= 0:
        return None
    number = str(row["transaction_id"])
    at = datetime.fromtimestamp(int(row["date_close"]) / 1000, UTC)
    return Operation(external_hash=external_hash(number), op_type="withdrawal", at=at, day=at.astimezone(st.TZ).date(),
                     amount=-paid, currency=CURRENCY, description=f"Veranda, чек № {number}",
                     raw={"transaction_id": number, "payed_sum": str(_minor(row["payed_sum"]))})


def external_hash(number: str) -> str:
    return "poster:" + number


async def charges(start: date, end: date) -> tuple[list[Operation], list[str]]:
    """Списания с депозита за период и ключи чеков, где списания нет (удалён, открыт, оплачен иначе)."""
    client_id = _options()[1]
    rows = await _query(CHECKS, type="clients", id=client_id, status=0, timezone="client",
                        dateFrom=f"{start:%Y%m%d}", dateTo=f"{end:%Y%m%d}")
    found, empty = [], []
    for row in rows:
        if str(row["client_id"]) != client_id:
            continue
        operation = _charge(row)
        if operation:
            found.append(operation)
        else:
            empty.append(external_hash(str(row["transaction_id"])))
    return found, empty
