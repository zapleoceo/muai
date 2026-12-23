"""Таблицы Входящих (миграции 090, 091, 124): элемент очереди и попытки разбора."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import BigIntPk, JsonType


class InboxItemRow(Base):
    """Одно входящее. Текст сообщения не хранится: только summary и ссылка на источник."""

    __tablename__ = "inbox_items"
    __table_args__ = (UniqueConstraint("source_kind", "source_ref", name="uq_inbox_items_source"),)

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    source_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    source: Mapped[str | None] = mapped_column(String(50))
    account: Mapped[str | None] = mapped_column(String(255))
    received_at: Mapped[datetime | None] = mapped_column(DateTime)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime)
    kind: Mapped[str | None] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="new")
    reaction: Mapped[str | None] = mapped_column(String(24))
    decision: Mapped[str | None] = mapped_column(String(32))
    summary: Mapped[str | None] = mapped_column(String(300))
    reason: Mapped[str | None] = mapped_column(Text)
    thread_key: Mapped[str | None] = mapped_column(String(255))
    counterparty_entity_id: Mapped[int | None] = mapped_column(BigInteger)
    task_id: Mapped[str | None] = mapped_column(String(128))
    owner_action_id: Mapped[int | None] = mapped_column(BigInteger)
    tx_id: Mapped[int | None] = mapped_column(BigInteger)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    decided_by: Mapped[str | None] = mapped_column(String(128))
    decision_ms: Mapped[int | None] = mapped_column(Integer)
    sla_state: Mapped[str | None] = mapped_column(String(16))
    job_state: Mapped[str | None] = mapped_column(String(16))
    steps: Mapped[list[dict[str, Any]]] = mapped_column(JsonType, nullable=False, default=list)
    kv_receipt: Mapped[dict[str, Any] | None] = mapped_column(JsonType)
    kv_job: Mapped[dict[str, Any] | None] = mapped_column(JsonType)
    # миграция 124; NULL — ещё не решено и читается как личное, False ставит только явное снятие
    personal: Mapped[bool | None] = mapped_column(Boolean)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )


class InboxAttemptRow(Base):
    """Одно обращение к шагу очереди Брокера при разборе входящего."""

    __tablename__ = "inbox_attempts"

    item_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("inbox_items.id", ondelete="CASCADE"), primary_key=True
    )
    n: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    queue: Mapped[str | None] = mapped_column(String(128))
    step: Mapped[int | None] = mapped_column(SmallInteger)
    provider: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(128))
    ms: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    error_kind: Mapped[str | None] = mapped_column(String(64))
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class OwnerActionRow(Base):
    """Действие владельца в чужой системе (миграция 092); подсказка к письму биржи и запись «Это ожидаемо»."""

    __tablename__ = "owner_actions"

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    system: Mapped[str] = mapped_column(String(64), nullable=False)
    account: Mapped[str] = mapped_column(String(255), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    recorded_by: Mapped[str | None] = mapped_column(String(128))
    confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    used_event_id: Mapped[int | None] = mapped_column(BigInteger)  # письмо, которому запись дала подсказку
