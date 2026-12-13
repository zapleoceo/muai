"""Политика маршрутизации Офиса v2 (миграция 074): допуски проектов и правила."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import BigIntPk, JsonType


class OfficeProjectGrantRow(Base):
    """Версия допуска проекта: только дописывание, текущая — наибольшая версия."""
    __tablename__ = "office_project_grants"
    __table_args__ = (
        CheckConstraint("version >= 1", name="ck_office_project_grants_version"),
        # регулярное выражение есть только в Postgres; SQLite-тесты держат ключ кодом
        CheckConstraint("project ~ '^[a-z0-9][a-z0-9_.-]{0,63}$'",
                        name="ck_office_project_grants_key").ddl_if(dialect="postgresql"),
    )

    room: Mapped[str] = mapped_column(String(64), primary_key=True)
    project: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    principals: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list)
    changed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class OfficeRoutingRuleRow(Base):
    """Блок office_routing_rules из контракта e0-1 дословно."""
    __tablename__ = "office_routing_rules"
    __table_args__ = (UniqueConstraint("task_type", "version"),)

    rule_id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    task_type: Mapped[str] = mapped_column(String(64), nullable=False)
    candidates: Mapped[Any] = mapped_column(JsonType, nullable=False)
    conditions: Mapped[Any] = mapped_column(JsonType, nullable=False, default=dict)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    changed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
