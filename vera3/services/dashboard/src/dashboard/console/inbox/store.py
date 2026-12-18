"""Откуда экран читает решение и состояние разбора: KV (по умолчанию) или inbox_items (INBOX_STORE=tables).

Запись в обоих режимах идёт в KV, копию в inbox_items делает триггер миграции 091,
поэтому переключение чтения не меняет ни данных, ни ответа экрана (T1 §10).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from sqlalchemy import String, and_, cast, select
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_console import ConsoleStudioItemRow as Kv
from vera_shared.db.models_inbox import InboxItemRow as Table

RECEIPT = "inbox_receipt"
JOB = "inbox_job"
MODES = ("kv", "tables")


def mode() -> str:
    value = os.getenv("INBOX_STORE", "kv").strip().lower() or "kv"
    if value not in MODES:
        raise ValueError(f"INBOX_STORE={value!r}: ожидается kv или tables")
    return value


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


def job_holds_event(skip_states: tuple[str, ...]) -> ColumnElement[bool]:
    """Есть задание быстрого разбора по E.id в состоянии вне skip_states."""
    if mode() == "tables":
        t = aliased(Table)
        return select(t.id).where(t.source_kind == "event", t.source_ref == cast(E.id, String),
                                  t.kv_job.is_not(None), t.job_state.notin_(skip_states)).exists()
    k = aliased(Kv)
    return select(k.id).where(k.kind == JOB, k.id == cast(E.id, String),
                              k.body["state"].as_string().notin_(skip_states)).exists()


def direct_receipts() -> Any:
    """Квитанции прямых поручений из пульта (ключ studio-…): (ключ, документ)."""
    if mode() == "tables":
        return select(Table.source_ref, Table.kv_receipt).where(
            Table.source_kind == "system", Table.source_ref.startswith("studio-"), Table.kv_receipt.is_not(None))
    return select(Kv.id, Kv.body).where(Kv.kind == RECEIPT, Kv.id.startswith("studio-"))
