"""Numeric receipts from broker jobs and Office runs. Never pass request/response bodies to storage."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from typing import Any

from sqlalchemy.exc import IntegrityError

from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow

log = logging.getLogger(__name__)


def _counter(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 2**31 else None


def cache_apart(tokens_in: int, cache: Any) -> bool:
    """The Claude CLI counts cache reads outside the input, and the Broker passes them on as they are.

    A part cannot exceed the whole, so a cache above the input proves it. Cache writes are not reported."""
    return type(cache) is int and cache > tokens_in


def full_input(tokens_in: int, cache: Any) -> int:
    """The input together with the cache reads, whichever way the provider counted them."""
    return tokens_in + cache if cache_apart(tokens_in, cache) else tokens_in


def _name(value: Any, size: int) -> str | None:
    if isinstance(value, str) and len(value) <= size and re.fullmatch(r"[\w./:+-]+", value):
        return value
    return None


def billing_evidence(data: dict[str, Any], provider: str | None = None) -> tuple[str, float | None]:
    """Only the serving tier and a separately attested debit count. Never infer a tier from cost_usd."""
    amount = data.get("billed_usd")
    if type(amount) not in (int, float) or not 0 <= amount < 1e12:
        amount = None
    tier = data.get("key_tier")
    mode = data.get("billing_type")
    serving = provider or data.get("provider")
    subscription = serving in ("codex-sub", "claude-sub") or mode == "subscription"
    # AIbroker's bills_on_free_key: OpenRouter can debit a paid route even on a free key.
    free = (serving != "openrouter" and tier in ("free", "trial")) or mode == "free"
    paid = tier == "paid" or mode == "paid" or (amount is not None and amount > 0)
    if sum((subscription, free, paid)) != 1:
        return "unknown", None
    if paid:
        return "paid", amount
    return ("subscription" if subscription else "free"), None


def usage_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Whitelist once, before a D1 decision can leave the queue adapter."""
    billing, billed = billing_evidence(data)
    cost = data.get("cost_usd")
    latency = _counter(data.get("latency_ms"))
    # Subscription jobs can omit provider latency. The broker measures execution
    # from first start to completion separately from the initial queue wait.
    if latency is None:
        latency = _counter(data.get("run_ms"))
    return {
        "billing_type": billing,
        "billed_usd": billed,
        "tokens_in": _counter(data.get("tokens_in")),
        "tokens_out": _counter(data.get("tokens_out")),
        "cache_read_tokens": _counter(data.get("cache_read_tokens")),
        "latency_ms": latency,
        "model_served": _name(data.get("model_served"), 100),
        "cost_usd": cost if type(cost) in (int, float) and 0 <= cost < 1e12 and math.isfinite(cost) else None,
    }


def usage_meter(
    data: dict[str, Any], *, agent: str | None = None, task_id: str | None = None, item: int | None = None,
    room: str | None = None,
) -> dict[str, Any]:
    values = usage_fields(data)
    return {
        **({"room": _name(room, 64)} if room else {}),
        "agent": _name(agent, 128),
        "task": _name(task_id, 128),
        "item": item,
        "served": values["model_served"],
        "cache": values["cache_read_tokens"],
        "billing_type": values["billing_type"],
        "billed_usd": values["billed_usd"],
        "priced": values["billed_usd"] is not None,
        "timed": values["latency_ms"] is not None,
        "counted": values["tokens_in"] is not None and values["tokens_out"] is not None,
    }


async def save_receipt(
    operation: str,
    ident: int,
    data: dict[str, Any],
    *,
    agent: str | None = None,
    task_id: str | None = None,
    room: str | None = None,
    item: int | None = None,
    success: bool = True,
    part: int | None = None,
    note: dict[str, str | int] | None = None,
) -> None:
    """Independent transaction. Re-reading a result must not charge a second time.

    `part` numbers the models of one session run, `note` holds its counters and enums, never text."""
    if type(ident) is not int or not 0 < ident < 2**63:
        return
    kind = {"office-run": "run", "office-session": "session"}.get(operation, "job")
    fields = usage_fields(data)
    account = data.get("key_label")
    try:
        async with asyncio.timeout(2), get_session() as db:
            db.add(
                UsageLogRow(
                    receipt_key=f"{kind}:{ident}" if part is None else f"{kind}:{ident}:{part}",
                    workflow=operation,
                    success=success,
                    provider=_name(data.get("provider"), 50) or "broker",
                    model=fields["model_served"] or "",
                    capability=kind,
                    tokens_in=fields["tokens_in"] or 0,
                    tokens_out=fields["tokens_out"] or 0,
                    cost_usd=fields["cost_usd"] or 0,
                    latency_ms=fields["latency_ms"],
                    meter={**usage_meter(fields, agent=agent, task_id=task_id, item=item, room=room), **(note or {})},
                    key_label=account if isinstance(account, str) and 0 < len(account) <= 64 else None,
                )
            )
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23505" and "UNIQUE" not in str(exc.orig):
            log.warning("Agent receipt rejected")
    except Exception as exc:
        log.warning("Agent receipt unavailable (%s)", type(exc).__name__)
