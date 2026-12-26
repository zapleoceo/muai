"""Учёт расхода вызовов AIbroker: meta ответа и зеркало в usage_log Веры."""
from __future__ import annotations

import logging
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow
from vera_shared.llm.usage_receipts import usage_meter

# Имя прежнего модуля: учёт жил в broker_client, фильтры журнала завязаны на него.
log = logging.getLogger("vera_shared.llm.broker_client")


async def _log_usage(meta: dict[str, Any], workflow: str | None,
                     event_id: int | None, capability: str | None) -> None:
    """Mirror broker's response into Vera's usage_log so dashboard works."""
    try:
        async with get_session() as s:
            s.add(UsageLogRow(
                # .get(key, default) only falls back when the KEY is absent —
                # broker responses seen under concurrent load can have the
                # key present with an explicit null (job raced/errored
                # mid-write), which .get() would pass straight through as
                # None into a NOT NULL column. `or` catches both cases.
                provider=meta.get("provider") or "broker",
                model=meta.get("model") or "",
                capability=capability or "",
                tokens_in=int(meta.get("tokens_in") or 0),
                tokens_out=int(meta.get("tokens_out") or 0),
                cost_usd=float(meta.get("cost_usd") or 0),
                latency_ms=int(meta.get("latency_ms") or 0),
                success=True,
                meter=meta.get("meter") or usage_meter(meta),
                receipt_key=meta.get("receipt_key"),
                workflow=workflow or "",
                event_id=event_id,
                request_id=(str(rid) if (rid := meta.get("request_id")) is not None else None),
                key_label=meta.get("key_label"),
            ))
    except Exception as e:
        log.warning("usage_log write failed: %s", type(e).__name__)


def _count(value: Any) -> int:
    """Счётчик токенов из ответа Брокера: мусор или отрицательное — 0, а не падение вызова."""
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _chat_meta(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider": data.get("provider"),
        "model": data.get("model"),
        "tokens_in": data.get("tokens_in", 0),
        "tokens_out": data.get("tokens_out", 0),
        "cost_usd": data.get("cost_usd") or 0.0,
        "latency_ms": data.get("latency_ms", 0),
        "request_id": data.get("request_id"),
        "key_label": data.get("key_label"),
        # подмножество tokens_in, прочитанное из кеша провайдера и записанное в него (B1)
        "cache_read_tokens": _count(data.get("cache_read_tokens")),
        "cache_write_tokens": _count(data.get("cache_write_tokens")),
    }
