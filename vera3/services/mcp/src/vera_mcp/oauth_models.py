"""Durable, room-scoped OAuth state. Secret values are never stored in cleartext.

`room_oauth_grants.source_kind` (migration 076) is the writer role the owner picked at consent."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from vera_shared.db.engine import Base
from vera_shared.room.source_kind import AGENT, SOURCE_KINDS

_SOURCE_KINDS_SQL = ", ".join(f"'{k}'" for k in SOURCE_KINDS)


class RoomOAuthClient(Base):
    __tablename__ = "room_oauth_clients"

    client_id: Mapped[str] = mapped_column(String(512), primary_key=True)
    encrypted_info: Mapped[str] = mapped_column(Text, nullable=False)


class RoomOAuthGrant(Base):
    __tablename__ = "room_oauth_grants"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    client_id: Mapped[str] = mapped_column(String(512), nullable=False)
    actor: Mapped[str | None] = mapped_column(String(64))
    data_json: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    family_id: Mapped[str | None] = mapped_column(String(64))
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False, default=AGENT,
                                             server_default=AGENT)

    __table_args__ = (
        CheckConstraint(f"source_kind IN ({_SOURCE_KINDS_SQL})",
                        name="ck_room_oauth_grants_source_kind"),
        Index("ix_room_oauth_grants_client", "client_id"),
        Index("ix_room_oauth_grants_family", "family_id"),
        Index("ix_room_oauth_grants_expires", "expires_at"),
    )
