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
# Seconds between card requests. On 24.12.2026 the card endpoint refused (10006) every request sent right after
# the previous one and accepted every one sent 2 s later.
CARD_PAUSE = 2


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
        self.card_at: float | None = None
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

    async def _pace(self) -> None:
        now = time.monotonic()
        if self.card_at is not None and (rest := self.card_at + CARD_PAUSE - now) > 0:
            await asyncio.sleep(rest)
        self.card_at = time.monotonic()

    async def query(self, path: str, **params: int | str) -> dict:
        """GET signs the query string, POST (card history) signs the JSON body it sends."""
        for attempt in range(_RATE_RETRIES):
            if path == _CARD:
                await self._pace()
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

    async def history(self, source: str, start: int, end: int, progress: dict) -> bool:
        """Read one list to its end, page by page. False: refused, the pages read so far stay in `progress`.

        Bybit can answer with fewer rows than `limit` asks for (about 10, judging by the reads of 24.12.2026),
        so a month can need many requests."""
        async def read(page: int) -> tuple[list[dict], int]:
            data = await self.query(_CARD, type=_TYPES[source], page=page, limit=500,
                                    createBeginTime=start, createEndTime=end - 1)
            if int(data.get("page", page)) != page:
                raise ValueError
            return ([_entry(self.scope, row, source == "authorizations", start, end) for row in _rows(data["data"])],
                    int(data["totalCount"]))

        try:
            kept = progress.get(source)
            # Rows can move between two calls while their number stays the same. Then the last kept page is different too.
            if kept and not _finished(kept) and await read(kept["page"]) != (kept["rows"][-kept["size"]:], kept["total"]):
                progress.pop(source)
            while not _finished(state := progress.get(source) or {"page": 0, "total": None, "rows": []}):
                rows, total = await read(page := state["page"] + 1)
                if state["total"] not in (None, total):
                    progress.pop(source)  # the list has changed, so the page numbers have moved
                    continue
                if not rows and len(state["rows"]) < total:
                    raise ValueError
                progress[source] = {"page": page, "size": len(rows), "total": total, "rows": state["rows"] + rows}
            return True
        except _FAILURES as exc:
            if not isinstance(exc, (BybitError, httpx.HTTPError)):
                progress.pop(source, None)  # the pages do not add up: read the list again
            if not isinstance(exc, BybitError):
                log.warning("Bybit card %s: %s", source, type(exc).__name__)
            return False


def _finished(state: dict) -> bool:
    return state["total"] is not None and len(state["rows"]) >= state["total"]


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


def _entry(scope: str, row: dict, auth: bool, start: int, end: int) -> dict:
    """What is kept of one row of a list: no card numbers and no raw provider fields."""
    try:
        when = int(row["txnCreate"])
        if not start <= when < end:
            return {"kind": "outside"}
        ref = row.get("txnId") or row.get("orderNo")
        if not ref:
            raise ValueError
        kind = _classify(row, auth)
        identity = json.dumps([scope, kind, ref, row.get("orderNo")])
        entry = {"id": hashlib.sha256(identity.encode()).hexdigest(), "kind": kind}
        # An approved hold is counted, settled later or not, and is never proof of spending.
        if kind in ("hold", "pending", "declined", "ignored"):
            return entry
        amount = _amount(row["basicAmount"]).lstrip("-")
        currency = str(row["basicCurrency"]).upper()
        if not re.fullmatch("[A-Z]{3}", currency) or not Decimal(amount):
            return {**entry, "kind": "ignored"}
        return {**entry, "at": when, "amount": amount, "currency": currency,
                "merchant": _merchant(row.get("merchName"))}
    except (ValueError, KeyError, TypeError, InvalidOperation, OverflowError):
        return {"kind": "ignored"}


def _collect(result: dict, progress: dict) -> None:
    """Only lists read to their end count: a truncated one is never presented as complete."""
    seen = set()
    for source in _TYPES:
        state = progress.get(source)
        for entry in state["rows"] if state and _finished(state) else ():
            if entry["kind"] == "outside" or entry.get("id") in seen:
                continue
            if "id" in entry:
                seen.add(entry["id"])
            if "at" in entry:
                result["transactions"].append(entry)
            else:
                result[entry["kind"]] += 1
    result["transactions"].sort(key=lambda item: item["at"], reverse=True)


@asynccontextmanager
async def reader() -> AsyncIterator[_Reader]:
    async with httpx.AsyncClient(base_url=_HOST, trust_env=False, follow_redirects=False, timeout=10) as client:
        yield _Reader(client)


async def snapshot(start_ms: int, end_ms: int, progress: dict | None = None, until: float | None = None) -> dict:
    """Current USD equity and proposals for [start_ms, end_ms). No raw provider errors or IDs.

    `progress` keeps the card pages already read and gains the new ones. The reading stops at `until` (loop time)
    with the error `partial`; the next call with the same `progress` and period goes on from there."""
    progress = {} if progress is None else progress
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
        try:
            async with asyncio.timeout_at(until):
                for source in _TYPES:
                    if not await reader.history(source, start_ms, end_ms, progress):
                        result["errors"].append(source)
        except TimeoutError:
            result["errors"].append("partial")
        _collect(result, progress)
        result["refusals"] = reader.refusals
    return result
