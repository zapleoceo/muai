"""Таблицы пульта: вход (миграция 072) и секреты владельца (078)."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, String, Text, func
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
    """Секрет владельца; value_enc — vera_shared.crypto (TOKEN_SECRET), пустой после отключения.

    generation — версия намерения: запись после внешней проверки идёт только при том же поколении.
    """
    __tablename__ = "console_secrets"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
