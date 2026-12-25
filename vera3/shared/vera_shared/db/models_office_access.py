"""Проверка доступа к проекту самим исполнителем (миграция 077): workspace владельца,
одноразовые пробы доступа и принятые результаты."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import JsonType


class OfficeAccessWorkspaceRow(Base):
    """Workspace, который владелец разрешил: чей, на какой машине, где и какой проект."""
    __tablename__ = "office_access_workspaces"

    workspace_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    room: Mapped[str] = mapped_column(String(64), nullable=False)
    project_key: Mapped[str] = mapped_column(String(64), nullable=False)
    repo: Mapped[str] = mapped_column(String(200), nullable=False)
    principal: Mapped[str] = mapped_column(String(64), nullable=False)
    machine: Mapped[str] = mapped_column(String(128), nullable=False)
    path: Mapped[str] = mapped_column(String(400), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class _BindingColumns:
    room: Mapped[str] = mapped_column(String(64), nullable=False)
    project_key: Mapped[str] = mapped_column(String(64), nullable=False)
    repo: Mapped[str] = mapped_column(String(200), nullable=False)
    principal: Mapped[str] = mapped_column(String(64), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    grant_version: Mapped[int] = mapped_column(Integer, nullable=False)


class OfficeAccessProbeRow(_BindingColumns, Base):
    """Одноразовая проба под привязку; хранится дайджест nonce, used_at — первая попытка."""
    __tablename__ = "office_access_probes"
    __table_args__ = (Index("ix_office_access_probes_expiry", "expires_at"),)

    nonce_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    issued_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class OfficeAccessResultRow(_BindingColumns, Base):
    """Последний принятый результат на (room, instance, project); новый заменяет старый."""
    __tablename__ = "office_access_results"
    __table_args__ = (
        PrimaryKeyConstraint("room", "instance_id", "project_key",
                             name="pk_office_access_results"),
        Index("ix_office_access_results_workspace", "workspace_id"),
        # 141: неистёкшие результаты комнаты (pick_executors, proven_results)
        Index("ix_office_access_results_live", "room", "expires_at"),
    )

    nonce_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    verified_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # head/remote_head, которые видел исполнитель: справка, не доказательство
    evidence: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
    accepted_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
