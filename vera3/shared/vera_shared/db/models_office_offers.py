"""Боевые оферы Офиса v2 (миграция 076): блок office_offers контракта e0-1."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    SmallInteger,
    String,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base

OFFER_STATES = ("sent", "accepted", "declined", "expired", "withdrawn")


class OfficeOfferRow(Base):
    """Офер задачи исполнителю; принять его можно только CAS office_accept."""
    __tablename__ = "office_offers"
    __table_args__ = (
        ForeignKeyConstraint(["room", "task_id"], ["room_tasks.room", "room_tasks.task_id"]),
        CheckConstraint("round >= 1", name="ck_office_offers_round"),
        CheckConstraint("state IN ('sent', 'accepted', 'declined', 'expired', 'withdrawn')",
                        name="ck_office_offers_state"),
        CheckConstraint("(state = 'accepted') = (accepted_fencing IS NOT NULL)",
                        name="ck_office_offers_fencing"),
        Index("uq_office_offers_accepted", "room", "task_id", "offer_epoch", unique=True,
              postgresql_where=text("state = 'accepted'"),
              sqlite_where=text("state = 'accepted'")),
        Index("ix_office_offers_open", "executor_id", "state", "expires_at"),
        Index("ix_office_offers_task", "room", "task_id", "offer_epoch"),
    )

    offer_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    room: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    executor_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("office_executors.executor_id"), nullable=False)
    round: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    offer_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="sent")
    reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    accepted_fencing: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
