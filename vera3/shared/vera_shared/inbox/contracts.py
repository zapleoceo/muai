"""Контракт Входящих (T1 §4.1, §4.2): кандидат от источника, элемент очереди, порт источника."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

Row = dict[str, Any]
RECEIPT = "inbox_receipt"

SOURCE_KINDS = ("event", "transaction", "system")
STATUSES = ("new", "deciding", "decided", "closed")
REACTIONS = (
    "assign",
    "reply_needed",
    "no_action",
    "spam",
    "expected",
    "security_alert",
    "to_finance",
    "needs_owner",
)


@dataclass(frozen=True)
class InboxCandidate:
    """Новое входящее от источника; cursor — позиция для следующего pull."""

    source_kind: str
    source_ref: str
    cursor: int
    source: str | None = None
    account: str | None = None
    received_at: datetime | None = None
    occurred_at: datetime | None = None
    thread_key: str | None = None
    kind: str | None = None
    summary: str | None = None
    tx_id: int | None = None


@dataclass(frozen=True)
class InboxItem:
    id: int
    source_kind: str
    source_ref: str
    source: str | None
    account: str | None
    received_at: datetime | None
    occurred_at: datetime | None
    kind: str | None
    status: str
    reaction: str | None
    decision: str | None
    summary: str | None
    reason: str | None
    thread_key: str | None
    task_id: str | None
    decided_at: datetime | None
    decided_by: str | None
    decision_ms: int | None
    sla_state: str | None
    job_state: str | None
    updated_at: datetime
    steps: list[dict[str, Any]] = field(default_factory=list)
    tx_id: int | None = None
    model_served: str | None = None


@dataclass(frozen=True)
class DispatcherReceipt:
    item_id: int
    room_status: str | None
    task_id: str | None = None


class InboxSource(Protocol):
    """Новый коннектор — новая реализация; диспетчер не меняется."""

    name: str

    async def pull(self, after_cursor: int, limit: int = 100) -> list[InboxCandidate]: ...  # noqa: F841 — параметр контракта, его читают реализации
