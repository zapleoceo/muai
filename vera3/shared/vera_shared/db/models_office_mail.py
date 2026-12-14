"""Приём входящих в Офис (миграция 086): курсор потребителя и журнал разобранных сигналов."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Index, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import JsonType


class OfficeMailCursorRow(Base):
    """Последнее обработанное событие `events` у одного потребителя."""
    __tablename__ = "office_mail_cursor"

    consumer: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_event_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class OfficeMailItemRow(Base):
    """Один сигнал — одна строка: ключ сигнала уникален, повтор из другого источника — дубль."""
    __tablename__ = "office_mail_items"
    __table_args__ = (Index("ix_office_mail_items_at", "created_at"),)

    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    decision: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    task_ids: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list)
    data: Mapped[dict[str, Any] | None] = mapped_column(JsonType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
