"""Department of agents (migration 127): one row per event, journal step, model turn, conversation and cursor."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Float, ForeignKey, Index, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from vera_shared.db.engine import Base
from vera_shared.db.models import JsonType

_RUN = "department_runs.id"


class DepartmentRunRow(Base):
    """One event and its current state. `details` holds the settings snapshot and the marks of the engine."""
    __tablename__ = "department_runs"
    __table_args__ = (Index("ix_department_runs_time", "updated_at"),
                      Index("ix_department_runs_state", "state"),
                      Index("ix_department_runs_duty", "duty", "created_at"))

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    external_id: Mapped[str] = mapped_column(Text, nullable=False)
    agent: Mapped[str | None] = mapped_column(Text)
    duty: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    priority: Mapped[str] = mapped_column(Text, nullable=False)  # Broker lane: interactive | batch
    rank: Mapped[int] = mapped_column(Integer, nullable=False)  # order inside a role, 0 is the most urgent
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    answer: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False)
    actions: Mapped[list[Any]] = mapped_column(JsonType, nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False)


class DepartmentStepRow(Base):
    """One line of the event journal."""
    __tablename__ = "department_steps"

    run_id: Mapped[str] = mapped_column(ForeignKey(_RUN, ondelete="CASCADE"), primary_key=True)
    n: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    stage: Mapped[str] = mapped_column(Text, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)


class DepartmentCallRow(Base):
    """One model turn. `target` and `request` are the exact POST, saved before it leaves."""
    __tablename__ = "department_calls"
    __table_args__ = (
        Index("ux_department_calls_ticket", "ticket", unique=True),
        Index("ux_department_calls_job", "job_id", unique=True))

    run_id: Mapped[str] = mapped_column(ForeignKey(_RUN, ondelete="CASCADE"), primary_key=True)
    n: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticket: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    job_id: Mapped[int | None] = mapped_column(BigInteger)
    target: Mapped[dict[str, Any] | None] = mapped_column(JsonType)
    request: Mapped[dict[str, Any] | None] = mapped_column(JsonType)
    reply: Mapped[dict[str, Any] | None] = mapped_column(JsonType)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    model_served: Mapped[str | None] = mapped_column(Text)
    billing_type: Mapped[str | None] = mapped_column(Text)
    tokens_in: Mapped[int | None] = mapped_column(BigInteger)
    tokens_out: Mapped[int | None] = mapped_column(BigInteger)
    cache_read_tokens: Mapped[int | None] = mapped_column(BigInteger)
    latency_ms: Mapped[int | None] = mapped_column(BigInteger)
    cost_usd: Mapped[float | None] = mapped_column(Float)
    billed_usd: Mapped[float | None] = mapped_column(Float)


class DepartmentMemoryRow(Base):
    """The last answer of one conversation."""
    __tablename__ = "department_memory"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class DepartmentPrefetchRow(Base):
    """Fingerprint of the data the model has already answered."""
    __tablename__ = "department_prefetch"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    digest: Mapped[str] = mapped_column(Text, nullable=False)
    run_id: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class DepartmentCursorRow(Base):
    """Listener position in one stream: `last` read id, frozen `high`, page `after`, writers in `wait`."""
    __tablename__ = "department_cursors"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    last: Mapped[int] = mapped_column(BigInteger, nullable=False)
    high: Mapped[int | None] = mapped_column(BigInteger)
    after: Mapped[list[Any] | None] = mapped_column(JsonType)
    wait: Mapped[list[Any] | None] = mapped_column(JsonType)
