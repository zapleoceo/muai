"""Таблицы пульта: вход (072, 140), секреты (078), отзывы входа (081), Студия (084), настройки (100),
история промптов (142)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Index, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import JsonType


class ConsoleSsoRedemptionRow(Base):
    """Одна строка на погашенный код входа; повтор упирается в первичный ключ."""
    __tablename__ = "console_sso_redemptions"
    __table_args__ = (Index("ix_console_sso_redemptions_at", "redeemed_at"),)

    code_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    redeemed_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class TelegramLoginRedemptionRow(Base):
    """Одна строка на использованную подпись входа через Telegram (миграция 140)."""
    __tablename__ = "telegram_login_redemptions"
    __table_args__ = (Index("ix_telegram_login_redemptions_at", "redeemed_at"),)

    signature_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    redeemed_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class ConsoleSecretRow(Base):
    """Секрет владельца; value_enc — vera_shared.crypto (TOKEN_SECRET), пустой после отключения.
    Записи `hub_oauth:<id>` (вход коннектора хаба) зашифрованы ключом хаба HUB_SECRET_KEY.

    generation — версия намерения: запись после внешней проверки идёт только при том же поколении.
    """
    __tablename__ = "console_secrets"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class ConsoleRevokedSessionRow(Base):
    """Отозванный вход пульта (миграция 081): кука с этим sid больше не действует."""
    __tablename__ = "console_revoked_sessions"
    __table_args__ = (Index("ix_console_revoked_sessions_at", "revoked_at"),)

    sid: Mapped[str] = mapped_column(String(32), primary_key=True)
    revoked_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class ClosedSessionRow(Base):
    """Закрытый вход Пульта или дашборда (миграция 147); строка `all` — время последнего «Выйти везде»."""
    __tablename__ = "closed_sessions"
    __table_args__ = (Index("ix_closed_sessions_at", "closed_at"),)

    session_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    closed_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class ConsoleStudioItemRow(Base):
    """Документ Студии (миграция 084): kind — policy, plan, run или attempt; id — ключ внутри kind.

    Индексы по body->>'at' и уникальный body->>'job_id' попыток — только в миграции:
    выражения над JSONB, SQLite в тестах их не строит.
    """
    __tablename__ = "console_studio_items"

    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    body: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False)


class ConsolePromptHistoryRow(Base):
    """Версия промпта Пульта (миграция 142); base — отпечаток шаблона кода, от которого её правили."""
    __tablename__ = "console_prompt_history"

    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    base: Mapped[str | None] = mapped_column(String(64), nullable=True)
    template: Mapped[str | None] = mapped_column(Text, nullable=True)
    action: Mapped[str] = mapped_column(String(8), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


class ConsolePrefRow(Base):
    """Настройка владельца пульта (миграция 100): окна, область, вид доски; value — JSON ≤16 КБ."""
    __tablename__ = "console_prefs"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JsonType, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
