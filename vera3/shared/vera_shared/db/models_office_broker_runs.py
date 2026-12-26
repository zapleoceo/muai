"""Прогоны серверных исполнителей и их паузы (миграция 148, broker_run_store.py)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import JsonType


class OfficeBrokerRunRow(Base):
    """Одна постановка. holder_instance и fencing — аренда, под которой прогон ведут сейчас."""
    __tablename__ = "office_broker_runs"
    __table_args__ = (
        Index("uq_office_broker_runs_unfinished", "room", "task_id", unique=True,
              postgresql_where=text("finished_at IS NULL"), sqlite_where=text("finished_at IS NULL")),
    )

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    room: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    principal: Mapped[str] = mapped_column(String(64), nullable=False)
    holder_instance: Mapped[str] = mapped_column(String(64), nullable=False)
    fencing: Mapped[int] = mapped_column(BigInteger, nullable=False)
    run_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    request: Mapped[dict[str, Any] | None] = mapped_column(JsonType, nullable=True)
    context: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict,
                                                    server_default=text("'{}'"))
    checks: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    unclear_since: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    unclear_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class OfficeBrokerPauseRow(Base):
    """Пауза исполнителя: scope — проект, `*` или `@quota`. streak — сбоев подряд."""
    __tablename__ = "office_broker_pauses"

    principal: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(64), primary_key=True)
    until: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    streak: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
