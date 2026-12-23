"""Личный депозит владельца в Poster: остаток и чеки одного клиента. Доступны только два метода чтения."""
from __future__ import annotations

import hashlib
import logging
import os
import re
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

import httpx
from vera_shared.finance.deposit_repo import CHARGED, Check

from dashboard.console.studio_team import state as st

HOST = "https://joinposter.com/api/"
CLIENT = "clients.getClient"
CHECKS = "dash.getTransactions"
READS = (CLIENT, CHECKS)
CURRENCY = "VND"
FAILURES = (httpx.HTTPError, ValueError, KeyError, TypeError, InvalidOperation)
_TOKEN = re.compile(r"([0-9]+):[0-9a-fA-F]{32}")  # <номер аккаунта>:<секрет>, dev.joinposter.com, authApi
_STATES = {"1": "open", "3": "removed"}
_CLOSED = "2"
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


async def _query(method: str, **params: str | int) -> list[dict]:
    """Все строки ответа обязаны быть про нашего клиента, иначе ответ не принимается целиком."""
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
    rows = body["response"]
    if not isinstance(rows, list) or any(str(row["client_id"]) != _env("CLIENT_ID") for row in rows):
        raise PosterError
    return rows


async def balance() -> Decimal:
    rows = await _query(CLIENT, client_id=_env("CLIENT_ID"))
    if len(rows) != 1:
        raise PosterError
    return _minor(rows[0]["ewallet"])


def _check(row: dict) -> Check | None:
    number, status = str(int(row["transaction_id"])), str(row["status"])
    if status != _CLOSED:
        # Незнакомый статус ничего не говорит о списании: прежние данные остаются.
        return Check(number, _STATES[status]) if status in _STATES else None
    paid = _minor(row["payed_ewallet"])
    if paid < 0:
        raise ValueError
    if paid == 0:
        return Check(number, "paid_otherwise")
    at = datetime.fromtimestamp(int(row["date_close"]) / 1000, UTC)
    return Check(number, CHARGED, at, at.astimezone(st.TZ).date(), paid, _minor(row["payed_sum"]))


async def checks(start: date, end: date) -> list[Check]:
    rows = await _query(CHECKS, type="clients", id=_env("CLIENT_ID"), status=0, timezone="client",
                        dateFrom=f"{start:%Y%m%d}", dateTo=f"{end:%Y%m%d}")
    return [check for row in rows if (check := _check(row))]
