"""Таблицы пульта: вход (миграция 072) и секреты владельца (078)."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Index, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base


class ConsoleSsoRedemptionRow(Base):
    """Одна строка на погашенный код входа; повтор упирается в первичный ключ."""
    __tablename__ = "console_sso_redemptions"
    __table_args__ = (Index("ix_console_sso_redemptions_at", "redeemed_at"),)

    code_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    redeemed_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class ConsoleSecretRow(Base):
    """Секрет, введённый владельцем в пульте; value_enc — vera_shared.crypto, ключ TOKEN_SECRET."""
    __tablename__ = "console_secrets"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_enc: Mapped[str] = mapped_column(Text, nullable=False)
    verified_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
