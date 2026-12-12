"""Конструктор агентов (миграция 071): определения по версиям, коннекторы хаба, задания."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import JsonType


class AgentDefRow(Base):
    """Append-only: правка определения — новая версия, прежние строки не меняются."""
    __tablename__ = "agent_defs"

    agent_def_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    persona: Mapped[str | None] = mapped_column(Text, nullable=True)
    app: Mapped[str] = mapped_column(String(16), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    changed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class AgentConnectorRow(Base):
    """connector — право хаба (`проект` / `проект/апстрим`); секреты остаются в хабе."""
    __tablename__ = "agent_connectors"
    __table_args__ = (ForeignKeyConstraint(["agent_def_id", "version"],
                                           ["agent_defs.agent_def_id", "agent_defs.version"]),)

    agent_def_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    connector: Mapped[str] = mapped_column(String(128), primary_key=True)
    scope: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)


class AgentAssignmentRow(Base):
    __tablename__ = "agent_assignments"
    __table_args__ = (
        ForeignKeyConstraint(["agent_def_id", "version"],
                             ["agent_defs.agent_def_id", "agent_defs.version"]),
        Index("ix_agent_assignments_def", "agent_def_id", "version"),
    )

    assignment_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    agent_def_id: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    output_schema: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False)
    priority: Mapped[str] = mapped_column(String(16), nullable=False, default="batch")
    deadline_s: Mapped[int] = mapped_column(Integer, nullable=False, default=600)
    schedule: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
