"""Таблицы Финансов (миграции 094–095). Операции KV туда кладёт триггер; здесь — то, чего в KV нет."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now


@dataclass(frozen=True)
class Operation:
    external_hash: str
    op_type: str
    at: datetime
    day: date
    amount: Decimal
    currency: str | None
    description: str | None = None
    balance_after: Decimal | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SyncResult:
    ok: bool
    imported: int = 0
    cursor_ms: int | None = None
    ret_code: int | None = None
    ret_msg: str | None = None
    missing_permission: str | None = None


async def bybit_account(scope: str) -> int:
    async with get_session() as s:
        return await s.scalar(
            text("SELECT fin_account_upsert('bybit', 'Bybit', 'USD', NULL, 'exchange', :ref)"),
            {"ref": "bybit:" + scope},
        )


async def upsert_operations(account_id: int, operations: list[Operation]) -> int:
    if not operations:
        return 0
    statement = text(
        "SELECT fin_tx_upsert(:account, :hash, :type, :at, :day, :amount, :currency, :balance,"
        " :description, CAST(:raw AS jsonb), NULL)"
    )
    async with get_session() as s:
        for op in operations:
            await s.execute(statement, {
                "account": account_id, "hash": op.external_hash, "type": op.op_type, "at": op.at,
                "day": op.day, "amount": op.amount, "currency": op.currency,
                "balance": op.balance_after, "description": op.description,
                "raw": json.dumps(op.raw, ensure_ascii=False, default=str),
            })
    return len(operations)


async def sync_cursor(source: str, scope: str, endpoint: str) -> int | None:
    async with get_session() as s:
        return await s.scalar(
            text("SELECT cursor_ms FROM fin_sync_state WHERE source=:source AND scope=:scope AND endpoint=:endpoint"),
            {"source": source, "scope": scope, "endpoint": endpoint},
        )


async def record_sync(source: str, scope: str, endpoint: str, result: SyncResult) -> None:
    now = utc_naive_now()
    async with get_session() as s:
        await s.execute(text(
            "INSERT INTO fin_sync_state AS s (source, scope, endpoint, cursor_ms, last_attempt_at, last_ok_at,"
            " ret_code, ret_msg, missing_permission, imported)"
            " VALUES (:source, :scope, :endpoint, :cursor, :now, CASE WHEN :ok THEN CAST(:now AS timestamp) END,"
            " :code, :msg, :missing, :imported)"
            " ON CONFLICT (source, scope, endpoint) DO UPDATE SET"
            " cursor_ms = coalesce(EXCLUDED.cursor_ms, s.cursor_ms), last_attempt_at = EXCLUDED.last_attempt_at,"
            " last_ok_at = coalesce(EXCLUDED.last_ok_at, s.last_ok_at), ret_code = EXCLUDED.ret_code,"
            " ret_msg = EXCLUDED.ret_msg, missing_permission = EXCLUDED.missing_permission,"
            " imported = s.imported + EXCLUDED.imported, updated_at = EXCLUDED.last_attempt_at"
        ), {"source": source, "scope": scope, "endpoint": endpoint, "cursor": result.cursor_ms, "now": now,
            "ok": result.ok, "code": result.ret_code, "msg": (result.ret_msg or None) and result.ret_msg[:300],
            "missing": result.missing_permission, "imported": result.imported})


async def sync_report(source: str) -> list[dict[str, Any]]:
    async with get_session() as s:
        rows = await s.execute(text(
            "SELECT endpoint, cursor_ms, last_attempt_at, last_ok_at, ret_code, ret_msg, missing_permission,"
            " imported FROM fin_sync_state WHERE source=:source ORDER BY endpoint"
        ), {"source": source})
        return [dict(r) for r in rows.mappings()]


async def parity() -> list[dict[str, Any]]:
    """Сверка KV и таблиц: число и суммы остатков по дням, число операций и записей."""
    async with get_session() as s:
        rows = await s.execute(text("SELECT check_name, kv, tables FROM finance_parity()"))
        return [{"check": r.check_name, "kv": int(r.kv), "tables": int(r.tables)} for r in rows]


# --- Чтение в форме KV (переключатель FINANCE_READ, docs/finance-store.md) ---

_ICT = timezone(timedelta(hours=7))


def _doc(value: Any) -> dict[str, Any]:
    return json.loads(value) if isinstance(value, str) else dict(value)


async def records() -> list[dict[str, Any]]:
    """Ручные записи как `console_studio_items` вида `finance`: полный документ лежит в `fin_records.kv`.
    Порядок тот же, что у KV (`body->>'at'` по убыванию, затем id)."""
    async with get_session() as s:
        rows = await s.execute(text("SELECT kv FROM fin_records ORDER BY kv->>'at' DESC, id DESC"))
        return [_doc(r.kv) for r in rows]


async def record(record_id: str) -> dict[str, Any] | None:
    async with get_session() as s:
        row = (await s.execute(text("SELECT kv FROM fin_records WHERE id = :id"), {"id": record_id})).first()
    return _doc(row.kv) if row else None


def _point(r: Any) -> dict[str, Any]:
    point: dict[str, Any] = {"account": r.name, "day": r.day.isoformat(),
                             "balance": None if r.amount is None else _plain(r.amount)}
    if r.source == "mono":
        point["mono"] = (r.provider_ref or "").removeprefix("mono:")
    if r.source == "bybit":
        point["provider"] = "bybit"
    if r.estimated or r.source == "mono":
        point["estimated"] = bool(r.estimated)
    if r.observed_at is not None:
        point["observed_at"] = r.observed_at.astimezone(_ICT).isoformat()
    return point


def _plain(amount: Decimal) -> str:
    text_ = format(amount, "f")
    return text_.rstrip("0").rstrip(".") if "." in text_ else text_


async def balance_points() -> dict[str, list[dict[str, Any]]]:
    """Точки `snapshots` документов `finance_balances` по валютам (`kv_ref`).
    В таблицах нет `ts` и `profile` точек Mono и полей документа (`rev`, `excluded`, `colors`, `hidden`),
    поэтому документ целиком из них не собрать: страницы остатков читают KV."""
    async with get_session() as s:
        rows = await s.execute(text(
            "SELECT b.kv_ref, a.name, a.provider_ref, b.day, b.amount, b.source, b.estimated, b.observed_at"
            " FROM fin_balances b JOIN fin_accounts a ON a.id = b.account_id"
            " WHERE b.kv_ref IS NOT NULL ORDER BY b.kv_ref, b.day, a.name"))
        result: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            result.setdefault(r.kv_ref, []).append(_point(r))
        return result
