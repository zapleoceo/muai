"""Курсы валют на дату (миграция 096). Строка = источник + день + пара."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, DateTime, Index, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base


class FxRateRow(Base):
    __tablename__ = "fx_rates"
    __table_args__ = (Index("ix_fx_rates_pair_day", "base", "quote", "day"),
                      CheckConstraint("rate > 0", name="ck_fx_rates_positive"))

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    base: Mapped[str] = mapped_column(String(16), primary_key=True)
    quote: Mapped[str] = mapped_column(String(16), primary_key=True)
    source: Mapped[str] = mapped_column(String(24), primary_key=True)
    rate: Mapped[Decimal] = mapped_column(Numeric(28, 10), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
