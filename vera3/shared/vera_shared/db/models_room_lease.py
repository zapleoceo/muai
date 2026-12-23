"""Экземпляры держателей аренды (миграция 067): сервер выдаёт instance, epoch растёт при reconnect."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import JsonType


class RoomLeaseInstanceRow(Base):
    """Хранится только sha256 секрета текущей эпохи: старый handle перестаёт резолвиться."""
    __tablename__ = "room_lease_instances"
    __table_args__ = (Index("ix_room_lease_instances_principal", "principal", "last_seen_at"),)

    instance_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    principal: Mapped[str] = mapped_column(String(64), nullable=False)
    epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    secret_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    client_info: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
