"""Текущие курсы валют (миграция 096). Строка = последний курс пары от источника."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, DateTime, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base


class FxRateRow(Base):
    __tablename__ = "fx_rates"
    __table_args__ = (CheckConstraint("rate > 0", name="ck_fx_rates_positive"),)

    base: Mapped[str] = mapped_column(String(16), primary_key=True)
    quote: Mapped[str] = mapped_column(String(16), primary_key=True)
    source: Mapped[str] = mapped_column(String(24), primary_key=True)
    rate: Mapped[Decimal] = mapped_column(Numeric(28, 10), nullable=False)
    quoted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
