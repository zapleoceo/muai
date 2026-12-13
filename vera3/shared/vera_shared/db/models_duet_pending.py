"""A Claude Duet Telegram send waiting for the owner's button in Vera's bot (migration 080)."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base


class DuetPendingSend(Base):
    __tablename__ = "telegram_duet_pending"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(512), nullable=False)
    # OAuth grant family that prepared it: revoke deletes the family and voids the send.
    grant_family: Mapped[str] = mapped_column(String(64), nullable=False)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    chat_title: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    reply_to: Mapped[int | None] = mapped_column(Integer)
    # Ciphertext (DUET_APPROVAL_SECRET), only until the decision or TTL; final states clear it.
    text: Mapped[str | None] = mapped_column(Text)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    notice_message_id: Mapped[int | None] = mapped_column(BigInteger)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    message_id: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (Index("ix_telegram_duet_pending_status", "status", "expires_at"),)
