"""Дисциплина O1 (миграция 099): журнал шагов «30 минут» и «ленивый агент» по карточкам."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import BigIntPk, JsonType


class OfficeDisciplineLogRow(Base):
    """Шаг лестницы для якоря карточки; в тени только запись, в боевом режиме ещё и действие.
    Режим входит в ключ: теневой шаг никогда не подавляет боевой на том же якоре."""
    __tablename__ = "office_discipline_log"
    __table_args__ = (
        UniqueConstraint("room", "task_id", "rule", "step", "anchor", "mode",
                         name="uq_office_discipline_step"),
        CheckConstraint("rule IN ('checkpoint', 'lazy')", name="ck_office_discipline_rule"),
        CheckConstraint("step IN ('remind', 'release', 'nudge', 'escalate', 'handoff')",
                        name="ck_office_discipline_step"),
        CheckConstraint("mode IN ('shadow', 'on')", name="ck_office_discipline_mode"),
        Index("ix_office_discipline_at", "decided_at"),
    )

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    room: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    rule: Mapped[str] = mapped_column(String(16), nullable=False)
    step: Mapped[str] = mapped_column(String(16), nullable=False)
    anchor: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    mode: Mapped[str] = mapped_column(String(8), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    holder: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target: Mapped[str | None] = mapped_column(String(64), nullable=True)
    data: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
