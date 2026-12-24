"""Read-only Bybit V5 portfolio and card queries. No orders, transfers or card mutations."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode

import httpx
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from vera_shared.redact import MASK, redact_secrets
from vera_shared.redact_view import redact_view

log = logging.getLogger(__name__)
_HOST = "https://api.bybit.com"
_TOTAL = "/v5/asset/total-members-assets"
_WALLET = "/v5/account/wallet-balance"
_CARD = "/v5/card/transaction/query-asset-records"
_TYPES = {"purchases": "SIDE_QUERY_FINANCIAL_ALL", "refunds": "SIDE_QUERY_FINANCIAL_REFUND",
          "authorizations": "SIDE_QUERY_AUTH_ALL"}
_FAILURES = (httpx.HTTPError, ValueError, KeyError, TypeError, InvalidOperation)
_RATE_LIMITED = 10006
_RATE_RETRIES = 3


class BybitError(ValueError):
    """Bybit answered with retCode != 0; the code and message carry no key material."""

    def __init__(self, path: str, code: int, message: str):
        super().__init__(f"{path}: retCode={code} retMsg={message}")
        self.path, self.code, self.message = path, code, message


_credentials: ContextVar[tuple[str, str] | None] = ContextVar("bybit_credentials", default=None)


@contextmanager
def credentials(key: str, pem: str) -> Iterator[None]:
    token = _credentials.set((key, pem))
    try:
        yield
    finally:
        _credentials.reset(token)


def _env(name: str) -> str:
    return os.getenv("VERA_BYBIT_" + name, "").strip()


def _options() -> tuple[str, str, str, str]:
    stored = _credentials.get()
    if stored:
        return stored[0], "", base64.b64encode(stored[1].encode()).decode(), ""
    return _env("API_KEY"), _env("API_SECRET"), _env("PRIVATE_KEY_B64"), _env("PRIVATE_KEY_FILE")


def configured() -> bool:
    key, *methods = _options()
    return bool(key) and sum(map(bool, methods)) == 1


def account_scope() -> str:
    return hashlib.sha256(_options()[0].encode()).hexdigest() if configured() else ""


class _Reader:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.key, self.secret, encoded, path = _options()
        self.scope = account_scope()
        # Codes only: the console shows this report, and provider messages stay in the log.
        self.refusals: dict[str, int] = {}
        self.private: rsa.RSAPrivateKey | None = None
        if not self.secret:
            pem = base64.b64decode(encoded, validate=True) if encoded else Path(path).read_bytes()
            private = serialization.load_pem_private_key(pem, password=None)
            if not isinstance(private, rsa.RSAPrivateKey):
                raise ValueError
            self.private = private

    def headers(self, payload: str) -> dict[str, str]:
        timestamp = str(time.time_ns() // 1_000_000)
        window = "5000"
        data = (timestamp + self.key + window + payload).encode()
        if self.private:
            signature = self.private.sign(data, padding.PKCS1v15(), hashes.SHA256())
            value = base64.b64encode(signature).decode()
        else:
            value = hmac.digest(self.secret.encode(), data, "sha256").hex()
        return {"X-BAPI-API-KEY": self.key, "X-BAPI-SIGN": value, "X-BAPI-TIMESTAMP": timestamp,
                "X-BAPI-RECV-WINDOW": window, "Content-Type": "application/json"}

    async def query(self, path: str, **params: int | str) -> dict:
        """GET signs the query string, POST (card history) signs the JSON body it sends."""
        for attempt in range(_RATE_RETRIES):
            if path == _CARD:
                # Query parameters with an empty body are refused as param_illegal (120110001).
                body = json.dumps(params, separators=(",", ":"))
                response = await self.client.post(path, content=body, headers=self.headers(body))
            elif path.startswith("/v5/"):
                response = await self.client.get(path, params=params, headers=self.headers(urlencode(params)))
            else:
                raise ValueError
            response.raise_for_status()
            data = _dict(response.json())
            code, message = int(data["retCode"]), str(data.get("retMsg", ""))[:200]
            if code == 0:
                return _dict(data["result"])
            log.warning("Bybit %s: retCode=%s retMsg=%s", path, code, message)
            if code != _RATE_LIMITED or attempt == _RATE_RETRIES - 1:
                self.refusals[path] = code
                raise BybitError(path, code, message)
            await asyncio.sleep(2 ** (attempt + 1))
        raise AssertionError

    async def portfolio(self, result: dict) -> None:
        try:
            group = await self.query(_TOTAL)
            if group["stat"] != 0 or any(
                a["stat"] != 0 or any(i.get("stat", 0) for i in _rows(a.get("items", [])))
                for a in _rows(group.get("list", []))
            ):
                raise ValueError
            result.update(scope="all", total_usd=_amount(group["total"]))
            return
        except _FAILURES:
            result["errors"].append("portfolio")
        try:
            wallet = await self.query(_WALLET, accountType="UNIFIED")
            unified, = (a for a in _rows(wallet["list"]) if a["accountType"] == "UNIFIED")
            result.update(scope="unified", total_usd=_amount(unified["totalEquity"]))
        except _FAILURES:
            result["errors"].append("unified")

    async def history(self, kind: str, start: int, end: int) -> list[dict] | None:
        rows: list[dict] = []
        page = 1
        try:
            while True:
                data = await self.query(_CARD, type=_TYPES[kind], page=page, limit=500,
                                        createBeginTime=start, createEndTime=end - 1)
                batch = _rows(data["data"])
                rows.extend(batch)
                if len(rows) >= int(data["totalCount"]):
                    return rows
                if not batch or int(data.get("page", page)) != page:
                    raise ValueError
                page += 1
        except _FAILURES as exc:
            if not isinstance(exc, BybitError):
                log.warning("Bybit card %s: %s", kind, type(exc).__name__)
            # Never present a truncated series as complete.
            return None


def _dict(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError
    return value


def _rows(value: object) -> list[dict]:
    if not isinstance(value, list):
        raise ValueError
    return [_dict(row) for row in value]


def _amount(value: object) -> str:
    amount = Decimal(str(value))
    if not amount.is_finite() or abs(amount) >= 10**15:
        raise ValueError
    return format(amount.quantize(Decimal("0.00000001")), "f").rstrip("0").rstrip(".") or "0"


def _merchant(value: object) -> str:
    """Shop name without card numbers and secrets; empty when nothing but the mask is left."""
    name = redact_secrets(redact_view(" ".join(str(value or "").split())))
    return name[:160].strip() if re.search(r"\w", name.replace(MASK, "")) else ""


def _classify(row: dict, auth: bool) -> str:
    trade, status = str(row.get("tradeStatus")), str(row.get("status"))
    if trade == "3":
        return "ignored"
    if trade == "2" or status == "2":
        return "declined"
    if trade == "0" or status in ("-1", "0"):
        return "pending"
    if auth:
        return "hold"
    if trade == status == "1":
        return {"3": "expense", "7": "expense", "5": "refund"}.get(str(row.get("side")), "ignored")
    return "ignored"


def _collect(result: dict, scope: str, groups: list[list[dict] | None], start: int, end: int) -> None:
    seen = set()
    for source, rows in zip(_TYPES, groups, strict=True):
        if rows is None:
            result["errors"].append(source)
            continue
        for row in rows:
            kind = _classify(row, source == "authorizations")
            try:
                when = int(row["txnCreate"])
                if not start <= when < end:
                    continue
                ref = row.get("txnId") or row.get("orderNo")
                if not ref:
                    raise ValueError
                identity = json.dumps([scope, kind, ref, row.get("orderNo")])
                key = hashlib.sha256(identity.encode()).hexdigest()
                if key in seen:
                    continue
                seen.add(key)
                # An approved hold is counted, settled later or not, and is never proof of spending.
                if kind in ("hold", "pending", "declined", "ignored"):
                    result[kind] += 1
                    continue
                amount = _amount(row["basicAmount"]).lstrip("-")
                currency = str(row["basicCurrency"]).upper()
                if not re.fullmatch("[A-Z]{3}", currency) or not Decimal(amount):
                    raise ValueError
                result["transactions"].append({"id": key, "at": when, "kind": kind, "amount": amount,
                                               "currency": currency, "merchant": _merchant(row.get("merchName"))})
            except (ValueError, KeyError, TypeError, InvalidOperation, OverflowError):
                result["ignored"] += 1
    result["transactions"].sort(key=lambda item: item["at"], reverse=True)


@asynccontextmanager
async def reader() -> AsyncIterator[_Reader]:
    async with httpx.AsyncClient(base_url=_HOST, trust_env=False, follow_redirects=False, timeout=10) as client:
        yield _Reader(client)


async def snapshot(start_ms: int, end_ms: int) -> dict:
    """Current USD equity and proposals for [start_ms, end_ms). No raw provider errors or IDs."""
    result: dict = {"configured": configured(), "total_usd": None, "scope": None, "transactions": [],
                    "hold": 0, "pending": 0, "declined": 0, "ignored": 0, "errors": []}
    if not result["configured"]:
        if any(_options()):
            result["errors"].append("config")
        return result
    async with httpx.AsyncClient(base_url=_HOST, trust_env=False, follow_redirects=False, timeout=10) as client:
        try:
            reader = _Reader(client)
        except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
            result.update(configured=False, errors=["config"])
            return result
        if start_ms >= end_ms:
            await reader.portfolio(result)
            return result
        # The card endpoint rate-limits parallel requests (10006), so the three kinds go one by one.
        await reader.portfolio(result)
        groups = [await reader.history(kind, start_ms, end_ms) for kind in _TYPES]
        _collect(result, reader.scope, groups, start_ms, end_ms)
        result["refusals"] = reader.refusals
    return result
