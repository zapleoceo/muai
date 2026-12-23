"""Owner's reaction rules for new incoming Telegram messages, and their text-free journal."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import BigIntPk, JsonType
from vera_shared.timeutil import OWNER_TZ

DEFAULT_TZ = OWNER_TZ


class TelegramReactRule(Base):
    __tablename__ = "telegram_react_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    chat_ids: Mapped[list[int] | None] = mapped_column(JsonType)
    sender_ids: Mapped[list[int] | None] = mapped_column(JsonType)
    chat_kinds: Mapped[list[str] | None] = mapped_column(JsonType)
    keywords: Mapped[list[str] | None] = mapped_column(JsonType)
    weekdays: Mapped[list[int] | None] = mapped_column(JsonType)
    hour_from: Mapped[int | None] = mapped_column(SmallInteger)
    hour_to: Mapped[int | None] = mapped_column(SmallInteger)
    tz: Mapped[str] = mapped_column(String(64), nullable=False, default=DEFAULT_TZ)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    digest_minutes: Mapped[int | None] = mapped_column(Integer)
    instructions: Mapped[str | None] = mapped_column(Text)
    allow_llm: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    llm_notice_due: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        CheckConstraint("action IN ('none', 'notify', 'digest', 'draft')",
                        name="ck_telegram_react_rules_action"),
    )


class TelegramReactLog(Base):
    __tablename__ = "telegram_react_log"

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    rule_id: Mapped[int | None] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # "<marked chat id>:<Telegram message id>": one message stored as two events is one claim.
    message_key: Mapped[str | None] = mapped_column(String(48))

    __table_args__ = (
        Index("ux_telegram_react_log_event", "event_id", unique=True),
        Index("ux_telegram_react_log_message", "message_key", unique=True),
        Index("ix_telegram_react_log_action", "action", "created_at"),
    )


class TelegramReactCursor(Base):
    __tablename__ = "telegram_react_cursor"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    last_event_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
