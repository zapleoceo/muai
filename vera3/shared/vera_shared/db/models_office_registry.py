"""Реестр исполнителей Офиса v2 (миграция 075) и паспорт v3 с самоотчётами (093)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import BigIntPk, JsonType


class OfficeExecutorRow(Base):
    """Исполнитель = экземпляр аренды; статус, tier и готовность пишет только сервер."""
    __tablename__ = "office_executors"
    __table_args__ = (
        CheckConstraint("status IN ('enrolling', 'ready', 'busy', 'sleeping', 'quota', "
                        "'offline', 'disabled')", name="ck_office_executors_status"),
        CheckConstraint("max_parallel BETWEEN 1 AND 16", name="ck_office_executors_parallel"),
        CheckConstraint("quota_state IN ('ok', 'low', 'exhausted')",
                        name="ck_office_executors_quota"),
        Index("ix_office_executors_ready", "status", "ready_until"),
        # 141: живые для подбора (registry_repo.pick_executors) без чтения мёртвого хвоста
        Index("ix_office_executors_ready_until", "ready_until"),
    )

    executor_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("room_lease_instances.instance_id"), primary_key=True)
    principal: Mapped[str] = mapped_column(String(64), nullable=False)
    runtime: Mapped[str] = mapped_column(String(64), nullable=False)
    machine: Mapped[str] = mapped_column(String(128), nullable=False)
    account: Mapped[str | None] = mapped_column(String(64), nullable=True)
    agent_def_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="enrolling")
    # расширение e0-3: эпоха экземпляра, при которой выставлен статус (resume его обнуляет)
    epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    # заявка клиента; в снимок маршрутизации не попадает без серверной проверки (#8791)
    projects_available: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list)
    max_parallel: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    capabilities: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list)
    tier: Mapped[str] = mapped_column(String(32), nullable=False, default="probe")
    quota_state: Mapped[str] = mapped_column(String(16), nullable=False, default="ok")
    quota_reset_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    paused_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ready_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
    # паспорт v3 (093): последний самоотчёт сессии; модель только заявленная
    plan: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    account_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 121: имя учётки AIbroker у серверного исполнителя (owner, claude-2); email сюда не пишется
    broker_account: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[dict[str, Any] | None] = mapped_column(JsonType, nullable=True)
    hardware: Mapped[dict[str, Any] | None] = mapped_column(JsonType, nullable=True)
    limits: Mapped[list[Any] | None] = mapped_column(JsonType, nullable=True)
    limits_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    limits_measured_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    work: Mapped[list[Any] | None] = mapped_column(JsonType, nullable=True)


class OfficeExecutorReportRow(Base):
    """Самоотчёт office_report целиком; хранится 14 дней."""
    __tablename__ = "office_executor_reports"
    __table_args__ = (Index("ix_office_executor_reports_exec", "executor_id", "at"),)

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    executor_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("office_executors.executor_id"), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    body: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)


class OfficeExecutorEventRow(Base):
    __tablename__ = "office_executor_events"
    __table_args__ = (Index("ix_office_executor_events_exec", "executor_id", "id"),)

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    executor_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("office_executors.executor_id"), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)


class OfficeProbeRow(Base):
    """Проба живости: дайджест challenge, без задачи, аренды и зачёта SLA."""
    __tablename__ = "office_probes"
    __table_args__ = (
        CheckConstraint("state IN ('sent', 'passed', 'failed', 'expired')",
                        name="ck_office_probes_state"),
        Index("ix_office_probes_exec", "executor_id", "state"),
    )

    probe_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    executor_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("office_executors.executor_id"), nullable=False)
    epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    challenge_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="sent")
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
