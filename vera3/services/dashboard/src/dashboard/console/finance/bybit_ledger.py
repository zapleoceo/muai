"""Read-only Bybit history into fin_transactions: per endpoint either imported rows or the refusal code."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field, replace
from decimal import InvalidOperation
from typing import Any

import httpx
from vera_shared.finance import repo
from vera_shared.finance.repo import SyncPosition, SyncResult

from dashboard.console.finance import bybit, bybit_guard, bybit_ops
from dashboard.console.finance.bybit_ops import Parser

log = logging.getLogger(__name__)
DAY = 86_400_000
OVERLAP = 3_600_000
MAX_WINDOWS = 12
MAX_PAGES = 40
PAUSE = 0.25
REQUEST_BUDGET = 15  # the card reader waits longer than this: see bybit_sync.CARD_WAIT
PERMISSION_DENIED = (10005,)
# Refusals about the key, the clock, the rate or the exchange itself: the saved page is still good.
KEEP_PAGE = (10000, 10002, 10003, 10004, 10005, 10006, 10010, 10016, 10018, 33004)
_FAILURES = (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, InvalidOperation, OverflowError)


@dataclass(frozen=True)
class Endpoint:
    key: str
    path: str
    list_key: str
    parse: Parser
    permission: str
    span: int | None = 7 * DAY - 1000
    limit: int = 50
    paging: str = "cursor"
    params: dict[str, int | str] = field(default_factory=dict)


ENDPOINTS = (
    *(Endpoint(f"execution:{c}", "/v5/execution/list", "list", bybit_ops.execution(c),
               "Orders / Trade: Read", limit=100, params={"category": c})
      for c in ("spot", "linear", "inverse", "option")),
    Endpoint("transaction_log", "/v5/account/transaction-log", "list", bybit_ops.transaction_log,
             "Unified Trading: Read", params={"accountType": "UNIFIED"}),
    Endpoint("deposit", "/v5/asset/deposit/query-record", "rows", bybit_ops.deposit,
             "Assets: Read", span=29 * DAY),
    Endpoint("withdrawal", "/v5/asset/withdraw/query-record", "rows", bybit_ops.withdrawal,
             "Assets: Read", span=29 * DAY, params={"withdrawType": 2}),
    Endpoint("transfer", "/v5/asset/transfer/query-inter-transfer-list", "list", bybit_ops.transfer,
             "Assets: Read"),
    Endpoint("convert", "/v5/asset/exchange/query-convert-history", "list", bybit_ops.convert,
             "Assets: Read", span=None, limit=100, paging="index"),
    Endpoint("exchange", "/v5/asset/exchange/order-record", "orderBody", bybit_ops.convert,
             "Assets: Read", span=None),
)


def _backfill_start(now_ms: int) -> int:
    days = int(os.getenv("FINANCE_BYBIT_BACKFILL_DAYS", "365"))
    return now_ms - days * DAY


async def _request(reader: object, scope: str, spec: Endpoint, params: dict[str, int | str]) -> dict:
    """The key is held for one request only, so a waiting card reader gets it between two pages."""
    async with bybit_guard.hold(scope), asyncio.timeout(REQUEST_BUDGET):
        return await reader.query(spec.path, **params)


def _params(spec: Endpoint, window: dict[str, Any]) -> dict[str, int | str]:
    params: dict[str, int | str] = {**spec.params, "limit": spec.limit}
    if spec.span is not None:
        params.update(startTime=window["start"], endTime=window["end"])
    if window["token"]:
        params["index" if spec.paging == "index" else "cursor"] = window["token"]
    return params


def _next_token(spec: Endpoint, window: dict[str, Any], data: dict, rows: int) -> int | str | None:
    if spec.paging == "index":
        return window["token"] + 1 if rows >= spec.limit else None
    return str(data.get("nextPageCursor") or "") or None if rows else None


def _open(spec: Endpoint, cursor: int | None, now_ms: int) -> dict[str, Any]:
    start = 0 if spec.span is None else cursor or _backfill_start(now_ms)
    end = now_ms if spec.span is None else min(start + spec.span, now_ms)
    return {"start": start, "end": end, "opened": now_ms, "token": 1 if spec.paging == "index" else ""}


def _finished(spec: Endpoint, window: dict[str, Any]) -> int:
    if spec.span is None:
        return window["opened"]
    # The last hour before the read began is read again next time: late postings keep their place.
    return max(window["start"], min(window["end"], window["opened"] - OVERLAP))


def _reopen(spec: Endpoint, window: dict[str, Any]) -> dict[str, Any]:
    """The exchange no longer accepts the saved page. Half the window needs half the pages, so the read moves on."""
    half = max(1000, (window["end"] - window["start"]) // 2)
    end = window["end"] if spec.span is None else min(window["end"], window["start"] + half)
    return {**window, "end": end, "token": 1 if spec.paging == "index" else ""}


async def _save(scope: str, spec: Endpoint, position: SyncPosition) -> SyncPosition:
    saved = await repo.save_position("bybit", scope, spec.key, position)
    if saved is None:
        raise bybit_guard.Busy
    return saved


async def _pages(reader: object, scope: str, account: int, spec: Endpoint,
                 position: SyncPosition) -> tuple[int, SyncPosition]:
    """Up to MAX_PAGES of position.resume. Rows, then the next page number are stored before the next request."""
    imported = 0
    for _ in range(MAX_PAGES):
        window = position.resume or {}
        try:
            data = await _request(reader, scope, spec, _params(spec, window))
            rows = data.get(spec.list_key) or []
            token = _next_token(spec, window, data, len(rows))
            if token and token == window["token"]:
                raise bybit.BybitError(spec.path, -1, "the page cursor does not move")
        except bybit.BybitError as exc:
            if window["token"] not in ("", 1) and exc.code not in KEEP_PAGE:
                await _save(scope, spec, replace(position, resume=_reopen(spec, window)))
            raise
        imported += await repo.upsert_operations(account, [spec.parse(row) for row in rows])
        if token is None:
            return imported, await _save(
                scope, spec, replace(position, cursor_ms=_finished(spec, window), resume=None))
        position = await _save(scope, spec, replace(position, resume={**window, "token": token}))
        await asyncio.sleep(PAUSE)
    return imported, position


async def _endpoint(reader: object, scope: str, account: int, spec: Endpoint, now_ms: int) -> SyncResult:
    position = await repo.sync_position("bybit", scope, spec.key)
    imported = 0
    for _ in range(MAX_WINDOWS):
        window = position.resume or _open(spec, position.cursor_ms, now_ms)
        count, position = await _pages(reader, scope, account, spec, replace(position, resume=window))
        imported += count
        # An unfinished window goes on in the next pass, so one busy endpoint does not take the time of the others.
        if position.resume or spec.span is None or window["end"] >= now_ms:
            break
    return SyncResult(ok=True, imported=imported, cursor_ms=position.cursor_ms)


async def _guarded(reader: object, scope: str, account: int, spec: Endpoint, now_ms: int) -> SyncResult:
    try:
        return await _endpoint(reader, scope, account, spec, now_ms)
    except bybit.BybitError as exc:
        missing = spec.permission if exc.code in PERMISSION_DENIED else None
        return SyncResult(ok=False, ret_code=exc.code, ret_msg=exc.message, missing_permission=missing)
    except _FAILURES as exc:
        log.warning("Bybit ledger %s: %s", spec.key, type(exc).__name__)
        return SyncResult(ok=False, ret_msg=type(exc).__name__)


async def sync() -> dict[str, SyncResult]:
    """One pass over every endpoint; the caller holds bybit_setup.active(). Busy ends the pass, the position stays."""
    scope = bybit.account_scope()
    if not scope:
        return {}
    account = await repo.bybit_account(scope)
    results: dict[str, SyncResult] = {}
    async with bybit.reader() as reader:
        for spec in ENDPOINTS:
            result = await _guarded(reader, scope, account, spec, int(time.time() * 1000))
            await repo.record_sync("bybit", scope, spec.key, result)
            log.info("Bybit ledger %s: ok=%s imported=%s retCode=%s missing=%s", spec.key, result.ok,
                     result.imported, result.ret_code, result.missing_permission)
            results[spec.key] = result
            await asyncio.sleep(PAUSE)
    return results
