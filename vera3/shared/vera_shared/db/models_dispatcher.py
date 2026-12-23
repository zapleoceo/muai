"""Тень Сервер-диспетчера (миграция 105): одно решение на входящее, без текста сообщения."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import JsonType


class DispatcherShadowRow(Base):
    __tablename__ = "dispatcher_shadow"
    __table_args__ = (Index("ix_dispatcher_shadow_decided", "decided_at"),)

    item_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    source_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    decision_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    sla_state: Mapped[str] = mapped_column(String(16), nullable=False)
    reaction: Mapped[str] = mapped_column(String(24), nullable=False)
    decided_by: Mapped[str] = mapped_column(String(128), nullable=False)
    rules_version: Mapped[str | None] = mapped_column(String(64))
    summary: Mapped[str | None] = mapped_column(String(300))
    reason: Mapped[str | None] = mapped_column(String(300))
    proposal: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
    attempts: Mapped[list[dict[str, Any]]] = mapped_column(JsonType, nullable=False, default=list)
    steps: Mapped[list[dict[str, Any]]] = mapped_column(JsonType, nullable=False, default=list)
