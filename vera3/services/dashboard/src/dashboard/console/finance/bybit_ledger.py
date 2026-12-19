"""Read-only Bybit history into fin_transactions: per endpoint either imported rows or the refusal code."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from decimal import InvalidOperation

import httpx
from vera_shared.finance import repo
from vera_shared.finance.repo import Operation, SyncResult

from dashboard.console.finance import bybit, bybit_ops
from dashboard.console.finance.bybit_ops import Parser

log = logging.getLogger(__name__)
DAY = 86_400_000
OVERLAP = 3_600_000
MAX_WINDOWS = 12
MAX_PAGES = 40
PAUSE = 0.25
PERMISSION_DENIED = (10005,)
_FAILURES = (httpx.HTTPError, ValueError, KeyError, TypeError, InvalidOperation, OverflowError)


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


async def _pages(reader: object, spec: Endpoint, window: dict[str, int]) -> list[Operation]:
    ops: list[Operation] = []
    token: str | int = 1 if spec.paging == "index" else ""
    for _ in range(MAX_PAGES):
        params = {**spec.params, **window, "limit": spec.limit}
        if spec.paging == "index":
            params["index"] = token
        elif token:
            params["cursor"] = token
        data = await reader.query(spec.path, **params)
        rows = data.get(spec.list_key) or []
        ops.extend(spec.parse(row) for row in rows)
        if spec.paging == "index":
            if len(rows) < spec.limit:
                return ops
            token = int(token) + 1
        else:
            token = str(data.get("nextPageCursor") or "")
            if not token or not rows:
                return ops
        await asyncio.sleep(PAUSE)
    raise ValueError(f"{spec.key}: more than {MAX_PAGES} pages in one window")


async def _endpoint(reader: object, scope: str, account: int, spec: Endpoint, now_ms: int) -> SyncResult:
    if spec.span is None:
        imported = await repo.upsert_operations(account, await _pages(reader, spec, {}))
        return SyncResult(ok=True, imported=imported, cursor_ms=now_ms)
    cursor = await repo.sync_cursor("bybit", scope, spec.key) or _backfill_start(now_ms)
    imported = 0
    for _ in range(MAX_WINDOWS):
        end = min(cursor + spec.span, now_ms)
        imported += await repo.upsert_operations(
            account, await _pages(reader, spec, {"startTime": cursor, "endTime": end}))
        # The open window is re-read next time: late postings keep their place.
        cursor = end if end < now_ms else max(cursor, now_ms - OVERLAP)
        await repo.record_sync("bybit", scope, spec.key, SyncResult(ok=True, imported=0, cursor_ms=cursor))
        if end >= now_ms:
            break
    return SyncResult(ok=True, imported=imported, cursor_ms=cursor)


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
    """One pass over every endpoint; the caller holds bybit_setup.active()."""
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
