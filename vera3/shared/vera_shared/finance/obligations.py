"""Обязательства «Я должен» / «Мне должны» (миграция 101, T1 §17.2, часть F7): запись и чтение.

Личный контур — только по списку: scope_ref обязательства должен быть в
confirmed_refs (vera_shared.finance.scope) или равен manual:self. Проверка
повторяется в момент записи, а не только при отборе.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

MANUAL_SELF = "manual:self"
LIVE = ("active", "paused")
FEED = ("planned", "due", "overdue", "partly_paid")
# Обязательство партии, которого коснулись после переноса: правка владельца (самого
# обязательства или его плана), правка агента, привязанная операция, основание. Такие при откате партии остаются.
_TOUCHED = (
    "SELECT o.id FROM fin_obligations o WHERE o.import_batch = :batch AND o.source = 'migration' AND ("
    " o.owner_fields <> '{}'::jsonb"
    " OR EXISTS (SELECT 1 FROM fin_plan_items p WHERE p.obligation_id = o.id"
    "  AND (p.generated_by IN ('owner', 'agent') OR p.tx_id IS NOT NULL))"
    " OR EXISTS (SELECT 1 FROM fin_obligation_sources x WHERE x.obligation_id = o.id))")
# Остаток = сумма минус оплаты. Если владелец сам задал остаток, считаем от его значения:
# value минус то, что оплачено после правки (оплачено сейчас − paid на момент правки).
_REMAINING = (
    "UPDATE fin_obligations o SET updated_at = :now, remaining_amount = GREATEST(CASE"
    " WHEN o.owner_fields -> 'remaining_amount' IS NOT NULL THEN"
    "  CAST(o.owner_fields -> 'remaining_amount' ->> 'value' AS numeric)"
    "  - (paid.total - CAST(o.owner_fields -> 'remaining_amount' ->> 'paid' AS numeric))"
    " ELSE o.total_amount - paid.total END, 0)"
    " FROM (SELECT coalesce(sum(paid_amount), 0) AS total FROM fin_plan_items WHERE obligation_id = :id"
    "  AND status IN ('paid', 'partly_paid')) paid"
    " WHERE o.id = :id AND (o.total_amount IS NOT NULL OR o.owner_fields -> 'remaining_amount' IS NOT NULL)")
OWNER_FIELDS = ("due_on", "due_text", "due_latest", "amount", "amount_is_estimate", "status")


@dataclass(frozen=True)
class PaidSlot:
    slot: str
    due_on: date
    amount: Decimal


@dataclass(frozen=True)
class ObligationDraft:
    direction: str
    kind: str
    title: str
    currency: str
    scope_ref: str
    source: str
    total_amount: Decimal | None = None
    remaining_amount: Decimal | None = None
    terms: str | None = None
    schedule: dict[str, Any] | None = None
    status: str = "active"
    confidence: float | None = None
    origin_ref: str | None = None
    paid: tuple[PaidSlot, ...] = field(default_factory=tuple)
    # Отметки владельца (миграция 111) — только для записи, которую завёл сам владелец.
    owner_fields: dict[str, Any] | None = None


def allowed_scope(refs: set[str]) -> list[str]:
    return sorted({*refs, MANUAL_SELF})


@asynccontextmanager
async def in_session(session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
    """Своя транзакция или транзакция вызывающего: тогда фиксирует и откатывает он."""
    if session is not None:
        yield session
        return
    async with get_session() as s:
        yield s


async def upsert_obligation(draft: ObligationDraft, refs: set[str], batch: str | None = None, *,
                            session: AsyncSession | None = None) -> tuple[int, bool] | None:
    """(id, создано). None — вне личного контура. Повтор с тем же origin_ref ничего не меняет."""
    if draft.scope_ref not in allowed_scope(refs):
        return None
    values = {
        "direction": draft.direction, "kind": draft.kind, "title": draft.title, "currency": draft.currency,
        "total": draft.total_amount, "remaining": draft.remaining_amount, "terms": draft.terms,
        "schedule": None if draft.schedule is None else json.dumps(draft.schedule, default=str),
        "status": draft.status, "source": draft.source, "confidence": draft.confidence,
        "scope": draft.scope_ref, "origin": draft.origin_ref, "batch": batch,
    }
    # Колонка owner_fields (111) называется только при отметках: перенос работает и на схеме 101.
    owner_col, owner_val = "", ""
    if draft.owner_fields is not None:
        owner_col, owner_val = ", owner_fields", ", CAST(:owner AS jsonb)"
        values["owner"] = json.dumps(draft.owner_fields, default=str)
    async with in_session(session) as s:
        created = await s.scalar(text(
            "INSERT INTO fin_obligations (direction, kind, title, currency, total_amount, remaining_amount, terms,"
            f" schedule, status, source, confidence, scope_ref, origin_ref, import_batch{owner_col})"
            " VALUES (:direction, :kind, :title, :currency, :total, :remaining, :terms, CAST(:schedule AS jsonb),"
            f" :status, :source, :confidence, :scope, :origin, :batch{owner_val})"
            " ON CONFLICT (origin_ref) WHERE origin_ref IS NOT NULL DO NOTHING RETURNING id"), values)
        ident = created or await s.scalar(
            text("SELECT id FROM fin_obligations WHERE origin_ref = :origin"), {"origin": draft.origin_ref})
        for paid in draft.paid if created else ():
            await s.execute(text(
                "INSERT INTO fin_plan_items (obligation_id, slot, direction, due_on, amount, currency, status,"
                " paid_amount, generated_by) VALUES (:id, :slot, :direction, :due, :amount, :currency, 'paid',"
                " :amount, 'migration') ON CONFLICT (obligation_id, slot) DO NOTHING"),
                {"id": ident, "slot": paid.slot, "direction": draft.direction, "due": paid.due_on,
                 "amount": paid.amount, "currency": draft.currency})
    return ident, created is not None


async def add_source(obligation_id: int, event_id: int, excerpt: str, *,
                     session: AsyncSession | None = None) -> bool:
    async with in_session(session) as s:
        added = await s.scalar(text(
            "INSERT INTO fin_obligation_sources (obligation_id, event_id, excerpt) VALUES (:id, :event, :excerpt)"
            " ON CONFLICT DO NOTHING RETURNING obligation_id"),
            {"id": obligation_id, "event": event_id, "excerpt": excerpt[:2000]})
    return added is not None


async def edit_plan_item(item_id: int, changes: dict[str, Any], refs: set[str]) -> bool:
    """Правка владельца: строка помечается owner, и ночной пересчёт её больше не трогает. Чужой контур — False."""
    unknown = set(changes) - set(OWNER_FIELDS)
    if unknown or not changes:
        raise ValueError(f"правка плана: недопустимые поля {sorted(unknown)}")
    assignments = ", ".join(f"{name} = :{name}" for name in changes)
    stmt = text(
        f"UPDATE fin_plan_items SET {assignments}, generated_by = 'owner', updated_at = :now WHERE id = :id"
        " AND obligation_id IN (SELECT id FROM fin_obligations WHERE scope_ref IN :allowed)"
    ).bindparams(bindparam("allowed", expanding=True))
    async with get_session() as s:
        result = await s.execute(stmt, {**changes, "id": item_id, "now": utc_naive_now(),
                                        "allowed": allowed_scope(refs)})
    return result.rowcount == 1


async def mark_paid(item_id: int, tx_id: int, paid_amount: Decimal) -> bool:
    """Закрыть платёж операцией. Повтор той же операцией ничего не добавляет: остаток считается заново."""
    async with get_session() as s:
        obligation = await s.scalar(text(
            "UPDATE fin_plan_items SET tx_id = :tx, paid_amount = :paid, updated_at = :now,"
            " status = CASE WHEN amount IS NULL OR :paid >= amount THEN 'paid' ELSE 'partly_paid' END"
            " WHERE id = :id AND (tx_id IS NULL OR tx_id = :tx) RETURNING obligation_id"),
            {"id": item_id, "tx": tx_id, "paid": paid_amount, "now": utc_naive_now()})
        if obligation is None:
            return False
        await s.execute(text(_REMAINING), {"id": obligation, "now": utc_naive_now()})
    return True


async def list_obligations(refs: set[str], direction: str) -> list[dict[str, Any]]:
    """Действующие обязательства в контуре со следующим платежом и списком полей, поправленных владельцем."""
    stmt = text(
        "SELECT o.id, o.direction, o.kind, o.title, o.currency, o.total_amount, o.remaining_amount, o.terms,"
        " o.status, o.source, o.schedule, jsonb_exists(to_jsonb(o), 'owner_fields') AS can_edit,"
        " ARRAY(SELECT jsonb_object_keys(to_jsonb(o) -> 'owner_fields') ORDER BY 1) AS edited,"
        " n.id AS next_id, n.due_on AS next_due_on, n.due_text AS next_due_text, n.amount AS next_amount,"
        " n.amount_is_estimate AS next_estimate"
        " FROM fin_obligations o LEFT JOIN LATERAL (SELECT p.id, p.due_on, p.due_text, p.amount, p.amount_is_estimate"
        "  FROM fin_plan_items p WHERE p.obligation_id = o.id AND p.status IN :open"
        "  ORDER BY coalesce(p.due_on, p.due_latest), p.id LIMIT 1) n ON true"
        " WHERE o.scope_ref IN :allowed AND o.direction = :direction AND o.status IN :live ORDER BY o.id"
    ).bindparams(*(bindparam(name, expanding=True) for name in ("allowed", "live", "open")))
    async with get_session() as s:
        rows = await s.execute(stmt, {"allowed": allowed_scope(refs), "direction": direction, "live": list(LIVE),
                                      "open": list(FEED)})
        return [dict(r) for r in rows.mappings()]


async def unscheduled_receivables(refs: set[str]) -> int:
    """Count active receivables without a structured due item; no amount or date is inferred."""
    stmt = text(
        "SELECT count(*) FROM fin_obligations o WHERE o.scope_ref IN :allowed"
        " AND o.direction = 'owed_to_me' AND o.status = 'active'"
        " AND NOT EXISTS (SELECT 1 FROM fin_plan_items p WHERE p.obligation_id = o.id"
        " AND p.status IN :open)"
    ).bindparams(bindparam("allowed", expanding=True), bindparam("open", expanding=True))
    async with get_session() as s:
        return int(await s.scalar(stmt, {"allowed": allowed_scope(refs), "open": list(FEED)}) or 0)


async def plan_feed(refs: set[str], start: date, end: date) -> list[dict[str, Any]]:
    """Лента платежей по сроку; плавающие — по крайнему сроку и с пометкой floating."""
    stmt = text(
        "SELECT p.id, p.obligation_id, o.title, o.kind, p.direction, p.due_on, p.due_text, p.due_latest, p.amount,"
        " p.amount_is_estimate, p.currency, p.status, o.schedule, p.due_on IS NULL AS floating"
        " FROM fin_plan_items p JOIN fin_obligations o ON o.id = p.obligation_id"
        " WHERE o.scope_ref IN :allowed AND p.status IN :open"
        " AND coalesce(p.due_on, p.due_latest) BETWEEN :start AND :end"
        " ORDER BY coalesce(p.due_on, p.due_latest), p.id"
    ).bindparams(bindparam("allowed", expanding=True), bindparam("open", expanding=True))
    async with get_session() as s:
        rows = await s.execute(stmt, {"allowed": allowed_scope(refs), "open": list(FEED), "start": start, "end": end})
        return [dict(r) for r in rows.mappings()]


async def live_titles(refs: set[str]) -> list[dict[str, Any]]:
    """Действующие обязательства контура без сумм: название, вид, направление, валюта."""
    stmt = text("SELECT id, title, kind, direction, currency FROM fin_obligations WHERE scope_ref IN :allowed AND status IN :live"
                " ORDER BY id").bindparams(*(bindparam(name, expanding=True) for name in ("allowed", "live")))
    async with get_session() as s:
        rows = await s.execute(stmt, {"allowed": allowed_scope(refs), "live": list(LIVE)})
        return [dict(r) for r in rows.mappings()]


async def paid_txs(refs: set[str]) -> dict[int, tuple[int, bool]]:
    """Операция → обязательство контура, платёж которого она закрыла, и действует ли оно ещё."""
    stmt = text("SELECT p.tx_id, o.id, o.status FROM fin_plan_items p JOIN fin_obligations o ON o.id = p.obligation_id"
                " WHERE o.scope_ref IN :allowed AND p.tx_id IS NOT NULL").bindparams(bindparam("allowed", expanding=True))
    async with get_session() as s:
        rows = await s.execute(stmt, {"allowed": allowed_scope(refs)})
        return {r.tx_id: (r.id, r.status in LIVE) for r in rows}


async def undo_import(batch: str) -> dict[str, Any]:
    """Откат одной партии переноса. Обязательства, которых после переноса коснулись владелец, агент
    или оплата (правка плана, привязанная операция, основание), не удаляются: их id — в kept."""
    params = {"batch": batch}
    async with get_session() as s:
        kept = list((await s.scalars(text(_TOUCHED + " ORDER BY o.id"), params)).all())
        result = await s.execute(text(
            "DELETE FROM fin_obligations WHERE import_batch = :batch AND source = 'migration'"
            f" AND id NOT IN ({_TOUCHED})"), params)
    return {"deleted": result.rowcount, "kept": kept}


async def migrated_totals() -> dict[tuple[str, str], tuple[int, Decimal]]:
    """Перенесённые записи календаря по (вид записи, валюта): число и сумма — для сверки, не для вывода."""
    async with get_session() as s:
        rows = await s.execute(text(
            "SELECT CASE WHEN direction = 'owed_to_me' THEN 'receivable' WHEN kind = 'bill' THEN 'bill'"
            " ELSE 'payable' END AS ledger_kind, currency, count(*) AS n,"
            " sum(coalesce(total_amount, CAST(schedule->>'amount' AS numeric))) AS total"
            " FROM fin_obligations WHERE source = 'migration' AND origin_ref LIKE 'ledger:%' GROUP BY 1, 2"))
        return {(r.ledger_kind, r.currency): (int(r.n), Decimal(r.total)) for r in rows}
