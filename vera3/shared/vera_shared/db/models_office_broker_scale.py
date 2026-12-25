"""Журнал расчёта числа серверных исполнителей (миграция 132, broker_scale_log.py)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import BigIntPk, JsonType


class OfficeBrokerScaleLogRow(Base):
    """Одна строка — решение расчёта для исполнителя в момент `at` (UTC без пояса)."""
    __tablename__ = "office_broker_scale_log"
    __table_args__ = (
        Index("ix_office_broker_scale_log_at", "at"),
        Index("ix_office_broker_scale_log_principal", "principal", "at"),
    )

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    mode: Mapped[str] = mapped_column(String(8), nullable=False)
    principal: Mapped[str] = mapped_column(String(64), nullable=False)
    n_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    new_runs: Mapped[int] = mapped_column(Integer, nullable=False)
    known: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reasons: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list)
    #: худшее за окно замеров; None — замеров нет
    mem_available_mb: Mapped[float | None] = mapped_column(Float, nullable=True)
    swap_used_mb: Mapped[float | None] = mapped_column(Float, nullable=True)
    swap_total_mb: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: остаток окна подписки, процентов; None — неизвестен или окна нет
    left_5h: Mapped[float | None] = mapped_column(Float, nullable=True)
    left_week: Mapped[float | None] = mapped_column(Float, nullable=True)
