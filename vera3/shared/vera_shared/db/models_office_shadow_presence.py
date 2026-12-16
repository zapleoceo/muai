"""Тень на каталоге присутствия (миграция 083): решение того же раунда, что и
office_dispatch_shadow (общий ключ и decided_at), но по присутствию в комнате;
measured_at — реальное время решения presence (пусто у пропуска); config — настройка."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import BigIntPk, JsonType


class OfficeDispatchShadowPresenceRow(Base):
    __tablename__ = "office_dispatch_shadow_presence"
    __table_args__ = (
        UniqueConstraint("room", "task_id", "offer_epoch", "round",
                         name="uq_office_dispatch_shadow_presence_round"),
        CheckConstraint("round BETWEEN 1 AND 4", name="ck_office_dispatch_shadow_presence_round"),
        Index("ix_office_dispatch_shadow_presence_at", "decided_at"),
    )

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    room: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    offer_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    round: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    due_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    rule_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    policy_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    executor_ids: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list)
    legacy_holder: Mapped[str | None] = mapped_column(String(64), nullable=True)
    config: Mapped[str] = mapped_column(String(200), nullable=False)
    measured_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
