"""Таблицы Финансов (миграции 094–095). Операции KV туда кладёт триггер; здесь — то, чего в KV нет."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import DateTime, bindparam, inspect, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.finance.explain_repo import (
    OWNER_ANSWER,
    explanation_field,
    explanation_join,
    row_lock,
)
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


@dataclass(frozen=True)
class SyncPosition:
    """Where a history read stands. `resume` is the unfinished window with its next page, `rev` counts the saves.

    `gap`: the exchange refused a page of a list without dates, so nobody has seen its end. Never complete.
    """

    cursor_ms: int | None = None
    resume: dict[str, Any] | None = None
    rev: int = 0
    gap: dict[str, Any] | None = None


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


async def _has(s: AsyncSession, table: str) -> bool:
    return await (await s.connection()).run_sync(lambda c: inspect(c).has_table(table))


async def _answered(s: AsyncSession) -> str:
    """Условие «владелец объяснил операцию сам»: в самой операции или ручной правкой объяснения."""
    said = f"COALESCE(({OWNER_ANSWER}), false)"
    if await _has(s, "fin_explanations"):
        said += " OR EXISTS (SELECT 1 FROM fin_explanations e WHERE e.tx_id = t.id AND e.edited_by_owner)"
    return f"({said})"


async def owner_answered(s: AsyncSession, keys: list[Any], by: Literal["external_hash", "id"] = "external_hash") -> set[Any]:
    """Какие из операций владелец уже объяснил сам. Строки остаются заблокированы до конца транзакции `s`.

    Ту же блокировку берут `feed.classify` и `explain_repo.owner_edit`: новый ответ ждёт нашей записи, а начатый
    раньше виден здесь. Ответ читает отдельный запрос: снимок первого сделан до ожидания блокировки.
    """
    if not keys or not await _has(s, "fin_transactions"):
        return set()
    these, args = f" FROM fin_transactions t WHERE t.{by} IN :keys", {"keys": keys}
    several = bindparam("keys", expanding=True)
    await s.execute(text(f"SELECT t.id{these} ORDER BY t.id{row_lock(s)}").bindparams(several), args)
    return set((await s.execute(
        text(f"SELECT t.{by}{these} AND {await _answered(s)}").bindparams(several), args)).scalars())


async def owner_explanations(refs: set[str], keys: list[str]) -> dict[str, str]:
    """Операции этих счетов, которые владелец объяснил сам: `external_hash` -> его слова. Только чтение."""
    if not refs or not keys:
        return {}
    async with get_session() as s:
        if not await _has(s, "fin_transactions"):
            return {}
        edited = await _has(s, "fin_explanations")
        words = explanation_field("explanation", edited)
        stmt = text(f"SELECT t.external_hash, {words} AS said FROM fin_transactions t"
                    f" JOIN fin_accounts a ON a.id = t.account_id{explanation_join(edited)}"
                    f" WHERE a.provider_ref IN :refs AND t.external_hash IN :keys AND {await _answered(s)}")
        rows = (await s.execute(stmt.bindparams(bindparam("refs", expanding=True), bindparam("keys", expanding=True)),
                                {"refs": sorted(refs), "keys": keys})).all()
    return {row.external_hash: row.said or "" for row in rows}


async def explained(refs: set[str], keys: list[str]) -> dict[str, tuple[str, datetime]]:
    """Готовые объяснения операций этих счетов, чьи бы ни были: `external_hash` -> слова и когда они записаны."""
    if not refs or not keys:
        return {}
    async with get_session() as s:
        if not await _has(s, "fin_transactions"):
            return {}
        f5 = await _has(s, "fin_explanations")
        words, at, state = (explanation_field(name, f5) for name in ("explanation", "explained_at", "status"))
        stmt = text(f"SELECT t.external_hash, {words} AS said, {at} AS at FROM fin_transactions t"
                    f" JOIN fin_accounts a ON a.id = t.account_id{explanation_join(f5)}"
                    f" WHERE a.provider_ref IN :refs AND t.external_hash IN :keys AND {state} = 'explained'")
        rows = (await s.execute(stmt.bindparams(bindparam("refs", expanding=True), bindparam("keys", expanding=True))
                                .columns(at=DateTime()), {"refs": sorted(refs), "keys": keys})).all()
    return {row.external_hash: (row.said or "", row.at or datetime.min) for row in rows}


async def fill_counterparty(s: AsyncSession, names: dict[str, str]) -> int:
    """Получатель от источника: `external_hash` -> имя. Записанное имя и операция с ответом владельца не меняются."""
    if not names or not await _has(s, "fin_transactions"):
        return 0
    filled, answered = 0, await _answered(s)
    for key, name in names.items():
        filled += (await s.execute(text(
            "UPDATE fin_transactions AS t SET counterparty_raw = :name, updated_at = :now"
            f" WHERE t.external_hash = :key AND coalesce(trim(t.counterparty_raw), '') = '' AND NOT {answered}"),
            {"name": name, "key": key, "now": utc_naive_now()})).rowcount
    return filled


async def sync_position(source: str, scope: str, endpoint: str) -> SyncPosition:
    async with get_session() as s:
        row = (await s.execute(
            text("SELECT cursor_ms, kv FROM fin_sync_state"
                 " WHERE source=:source AND scope=:scope AND endpoint=:endpoint"),
            {"source": source, "scope": scope, "endpoint": endpoint},
        )).one_or_none()
    saved = _doc(row.kv) if row and row.kv else {}
    return SyncPosition(row.cursor_ms if row else None, saved.get("resume"), saved.get("rev", 0),
                        saved.get("gap"))


async def save_position(source: str, scope: str, endpoint: str, new: SyncPosition) -> SyncPosition | None:
    """Saves only over the revision `new` was built from. None: another worker moved the position first."""
    now, rev = utc_naive_now(), new.rev + 1
    kv = {"rev": rev, **{k: v for k, v in (("resume", new.resume), ("gap", new.gap)) if v}}
    async with get_session() as s:
        saved = await s.scalar(text(
            "INSERT INTO fin_sync_state AS s (source, scope, endpoint, cursor_ms, kv, last_attempt_at, last_ok_at)"
            " VALUES (:source, :scope, :endpoint, :cursor, CAST(:kv AS jsonb), :now,"
            " CASE WHEN :ok THEN CAST(:now AS timestamp) END)"
            " ON CONFLICT (source, scope, endpoint) DO UPDATE SET"
            " cursor_ms = greatest(EXCLUDED.cursor_ms, s.cursor_ms), kv = EXCLUDED.kv,"
            " last_attempt_at = EXCLUDED.last_attempt_at, last_ok_at = coalesce(EXCLUDED.last_ok_at, s.last_ok_at),"
            " updated_at = EXCLUDED.last_attempt_at"
            " WHERE coalesce(CAST(s.kv->>'rev' AS bigint), 0) = :rev RETURNING TRUE"
        ), {"source": source, "scope": scope, "endpoint": endpoint, "cursor": new.cursor_ms, "now": now,
            "rev": new.rev, "kv": json.dumps(kv), "ok": not (new.resume or new.gap)})
    return replace(new, rev=rev) if saved else None


async def record_sync(source: str, scope: str, endpoint: str, result: SyncResult) -> None:
    now = utc_naive_now()
    async with get_session() as s:
        await s.execute(text(
            "INSERT INTO fin_sync_state AS s (source, scope, endpoint, cursor_ms, last_attempt_at, last_ok_at,"
            " ret_code, ret_msg, missing_permission, imported)"
            " VALUES (:source, :scope, :endpoint, :cursor, :now, CASE WHEN :ok THEN CAST(:now AS timestamp) END,"
            " :code, :msg, :missing, :imported)"
            " ON CONFLICT (source, scope, endpoint) DO UPDATE SET"
            " cursor_ms = greatest(EXCLUDED.cursor_ms, s.cursor_ms), last_attempt_at = EXCLUDED.last_attempt_at,"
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


async def scope_report(source: str, scope: str) -> list[dict[str, Any]]:
    async with get_session() as s:
        rows = await s.execute(text(
            "SELECT endpoint, last_attempt_at, last_ok_at, ret_code, ret_msg FROM fin_sync_state"
            " WHERE source=:source AND scope=:scope"), {"source": source, "scope": scope})
        return [dict(r) for r in rows.mappings()]


async def parity() -> list[dict[str, Any]]:
    """Сверка KV и таблиц: число и суммы остатков по дням, число операций и записей."""
    async with get_session() as s:
        rows = await s.execute(text("SELECT check_name, kv, tables FROM finance_parity()"))
        return [{"check": r.check_name, "kv": int(r.kv), "tables": int(r.tables)} for r in rows]


# --- Чтение в форме KV (переключатель FINANCE_READ, docs/finance-store.md) ---

def _doc(value: Any) -> dict[str, Any]:
    return json.loads(value) if isinstance(value, str) else dict(value)


# Один оператор — один снимок: сверка с KV и чтение таблицы не могут увидеть разные состояния.
_FRESH_READ = (
    "WITH k AS (SELECT id, body::jsonb AS body FROM console_studio_items WHERE kind = 'finance'),"
    " stale AS (SELECT count(*) AS n FROM k FULL JOIN fin_records r ON r.id = k.id"
    "           WHERE k.id IS NULL OR r.id IS NULL OR k.body IS DISTINCT FROM r.kv)"
    " SELECT (SELECT n FROM stale) AS stale,"
    " coalesce(jsonb_agg(r.kv ORDER BY r.kv->>'at' DESC, r.id DESC), '[]'::jsonb) AS docs FROM fin_records r"
)


async def records_if_fresh() -> list[dict[str, Any]] | None:
    """Ручные записи из таблиц, если зеркало совпадает с KV (те же id и документы); иначе None — читать KV.
    Сверка и чтение — один SQL-оператор (общий снимок). Документ `fin_records.kv` лежит как в KV; порядок
    как у KV (`body->>'at'` по убыванию, затем id)."""
    async with get_session() as s:
        row = (await s.execute(text(_FRESH_READ))).one()
    if row.stale:
        return None
    docs = json.loads(row.docs) if isinstance(row.docs, str) else row.docs
    return [dict(d) for d in docs]


async def record_if_fresh(record_id: str) -> tuple[bool, dict[str, Any] | None]:
    """(зеркало совпадает, документ). Для одной записи сверяется только она: нет с одной стороны или разные документы — не свежо."""
    async with get_session() as s:
        row = (await s.execute(text(
            "SELECT (SELECT body::jsonb FROM console_studio_items WHERE kind = 'finance' AND id = :id) AS kv,"
            " (SELECT kv FROM fin_records WHERE id = :id) AS pg"), {"id": record_id})).one()
    kv = None if row.kv is None else _doc(row.kv)
    pg = None if row.pg is None else _doc(row.pg)
    return kv == pg, pg


async def records_all() -> list[dict[str, Any]]:
    """Без проверки свежести: для сверки в режиме shadow."""
    async with get_session() as s:
        rows = await s.execute(text("SELECT kv FROM fin_records ORDER BY kv->>'at' DESC, id DESC"))
        return [_doc(r.kv) for r in rows]


async def record_all(record_id: str) -> dict[str, Any] | None:
    async with get_session() as s:
        row = (await s.execute(text("SELECT kv FROM fin_records WHERE id = :id"), {"id": record_id})).first()
    return _doc(row.kv) if row else None


async def account_refs() -> dict[str, str | None]:
    """Имя счёта без учёта регистра → provider_ref (None — ручной счёт): для личного контура переноса F7."""
    async with get_session() as s:
        rows = await s.execute(text("SELECT name, provider_ref FROM fin_accounts ORDER BY id"))
        return {r.name.strip().casefold(): r.provider_ref for r in rows}
