"""Диспетчер Офиса v2 (миграция 068): текущая эпоха оферов задачи и теневые решения."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import BigIntPk, JsonType


class OfficeTaskDispatchRow(Base):
    """Блок office_task_dispatch из контракта e0-1 дословно: эпоха растёт при перевыставлении."""
    __tablename__ = "office_task_dispatch"
    __table_args__ = (
        ForeignKeyConstraint(["room", "task_id"], ["room_tasks.room", "room_tasks.task_id"]),
        CheckConstraint("offer_epoch >= 1", name="ck_office_task_dispatch_epoch"),
    )

    room: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    offer_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class OfficeDispatchShadowRow(Base):
    """Тень: кому диспетчер предложил бы задачу в раунде; ничего не назначает."""
    __tablename__ = "office_dispatch_shadow"
    __table_args__ = (
        UniqueConstraint("room", "task_id", "offer_epoch", "round",
                         name="uq_office_dispatch_shadow_round"),
        CheckConstraint("round BETWEEN 1 AND 4", name="ck_office_dispatch_shadow_round"),
        Index("ix_office_dispatch_shadow_at", "decided_at"),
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
    # атрибут решения: версия допуска, при которой оно принято (074, #8791); не часть ключа
    policy_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    executor_ids: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list)
    legacy_holder: Mapped[str | None] = mapped_column(String(64), nullable=True)
