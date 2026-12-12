"""Ограничители Офиса (миграция 070): режимы, журнал срабатываний и журнал настроек."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import BigIntPk, JsonType


class OfficeGuardRow(Base):
    __tablename__ = "office_guards"

    guard_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="observe")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    changed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class OfficeGuardHitRow(Base):
    __tablename__ = "office_guard_hits"
    __table_args__ = (Index("ix_office_guard_hits_key", "guard_key", "at"),)

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    guard_key: Mapped[str] = mapped_column(
        String(64), ForeignKey("office_guards.guard_key"), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    room: Mapped[str | None] = mapped_column(String(64), nullable=True)
    task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    actor: Mapped[str | None] = mapped_column(String(64), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    would_block: Mapped[bool] = mapped_column(Boolean, nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class OfficeGuardChangeRow(Base):
    """Append-only: откат — новая версия с rollback_of, прежние строки не меняются."""
    __tablename__ = "office_guard_changes"
    __table_args__ = (UniqueConstraint("guard_key", "version"),)

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    guard_key: Mapped[str] = mapped_column(
        String(64), ForeignKey("office_guards.guard_key"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    prev_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    changed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    rollback_of: Mapped[int | None] = mapped_column(Integer, nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
