"""Локации устройств владельца (миграция 088). Доступ только владельцу."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base


class DeviceTokenRow(Base):
    __tablename__ = "device_tokens"

    device_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    label: Mapped[str | None] = mapped_column(String(120), nullable=True)
    token_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    retention_days: Mapped[int] = mapped_column(Integer, nullable=False, default=90)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class DeviceLocationRow(Base):
    __tablename__ = "device_locations"
    __table_args__ = (Index("ix_device_locations_ts", "ts"),)

    device_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("device_tokens.device_id", ondelete="CASCADE"),
        primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, primary_key=True)
    lat: Mapped[float] = mapped_column(Float, nullable=False)
    lon: Mapped[float] = mapped_column(Float, nullable=False)
    acc_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
