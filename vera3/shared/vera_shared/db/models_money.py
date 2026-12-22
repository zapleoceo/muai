"""Денежные факты событий (миграция 098). Строка = одна сумма с валютой из текста события."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import BigIntPk


class EventMoneyRow(Base):
    __tablename__ = "event_money"
    __table_args__ = (
        UniqueConstraint("event_id", "amount", "currency", "origin", name="uq_event_money"),
        CheckConstraint("origin IN ('text', 'attachment', 'media')", name="ck_event_money_origin"),
        Index("ix_event_money_amount_time", "amount", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        BigIntPk, ForeignKey("events.id", ondelete="CASCADE"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    origin: Mapped[str] = mapped_column(String(12), nullable=False, default="text")
    excerpt: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
