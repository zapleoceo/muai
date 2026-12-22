"""Откуда экран и разбор читают решение: inbox_items (tables) при едином разборе, KV при INBOX_TRIAGE=legacy.

INBOX_STORE задаёт источник явно. Документ KV и строку inbox_items пишет одна транзакция (триггер
миграции 091), поэтому переключение чтения не меняет ни данных, ни ответа экрана (T1 §10).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from sqlalchemy import String, and_, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_console import ConsoleStudioItemRow as Kv
from vera_shared.db.models_inbox import InboxItemRow as Table

from dashboard.console.inbox.triage_mode import unified

RECEIPT = "inbox_receipt"
JOB = "inbox_job"
MODES = ("kv", "tables")
DELEGATED = ("specialist", "fallback")


class MirrorGap(RuntimeError):
    """The decision did not reach inbox_items, so it must not be committed anywhere."""


def mode() -> str:
    value = os.getenv("INBOX_STORE", "").strip().lower() or ("tables" if unified() else "kv")
    if value not in MODES:
        raise ValueError(f"INBOX_STORE={value!r}: ожидается kv или tables")
    return value


async def confirm(db: AsyncSession, ident: int, receipt: dict[str, Any]) -> None:
    """The 091 trigger only warns when it fails. Here a decision without its row in inbox_items is refused."""
    if not unified() or mode() != "tables":
        return
    await db.flush()
    kept = await db.scalar(select(Table.kv_receipt).where(
        Table.source_kind == "event", Table.source_ref == str(ident)))
    if not kept or any(kept.get(key) != receipt.get(key) for key in ("decision", "at", "task_id")):
        raise MirrorGap


@dataclass(frozen=True)
class ReceiptJoin:
    target: Any
    on: ColumnElement[bool]
    body: Any


def receipt_join() -> ReceiptJoin:
    """Решение по событию E.id; body — документ квитанции в прежнем формате или NULL."""
    if mode() == "tables":
        t = aliased(Table)
        return ReceiptJoin(t, and_(t.source_kind == "event", t.source_ref == cast(E.id, String)), t.kv_receipt)
    k = aliased(Kv)
    return ReceiptJoin(k, and_(k.kind == RECEIPT, k.id == cast(E.id, String)), k.body)


def _event_job(states: tuple[str, ...], *, exclude: bool = False) -> ColumnElement[bool]:
    if mode() == "tables":
        t = aliased(Table)
        state = t.job_state.notin_(states) if exclude else t.job_state.in_(states)
        return select(t.id).where(t.source_kind == "event", t.source_ref == cast(E.id, String),
                                  t.kv_job.is_not(None), state).exists()
    k = aliased(Kv)
    value = k.body["state"].as_string()
    state = value.notin_(states) if exclude else value.in_(states)
    return select(k.id).where(k.kind == JOB, k.id == cast(E.id, String), state).exists()


def job_holds_event(skip_states: tuple[str, ...] = DELEGATED) -> ColumnElement[bool]:
    """Есть задание быстрого разбора по E.id в состоянии вне skip_states."""
    return _event_job(skip_states, exclude=True)


def job_delegated_event() -> ColumnElement[bool]:
    """Диспетчер передал первичное решение профильному обработчику."""
    return _event_job(DELEGATED)


def direct_receipts() -> Any:
    """Квитанции прямых поручений из пульта (ключ studio-…): (ключ, документ)."""
    if mode() == "tables":
        return select(Table.source_ref, Table.kv_receipt).where(
            Table.source_kind == "system", Table.source_ref.startswith("studio-"), Table.kv_receipt.is_not(None))
    return select(Kv.id, Kv.body).where(Kv.kind == RECEIPT, Kv.id.startswith("studio-"))
