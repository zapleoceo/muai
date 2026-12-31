"""Agent room: messages, leased tasks, and read cursors (migrations 047, 049, 067, 079, 124)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Mapped, mapped_column, query_expression, validates

from vera_shared.db.engine import Base
from vera_shared.db.models import BigIntPk, JsonType
from vera_shared.room.personal import private_project
from vera_shared.room.source_kind import SOURCE_KINDS
from vera_shared.room.task_status import STATUSES


class RoomMessageRow(Base):
    """Только дописывается; (room, message_id) — ключ идемпотентности клиента."""
    __tablename__ = "room_messages"
    __table_args__ = (
        UniqueConstraint("room", "message_id", name="uq_room_messages_message_id"),
        Index("ix_room_messages_room_id", "room", "id"),
        Index("ix_room_messages_created_at", "created_at"),
        Index("ix_room_messages_task", "room", "task_id", "id",
              postgresql_where=text("task_id IS NOT NULL"), sqlite_where=text("task_id IS NOT NULL")),
        # миграция 146: метки сессий агента и кто ещё писал из той же сессии
        Index("ix_room_messages_agent_session", "room", "from_agent", "from_session"),
        Index("ix_room_messages_session_agent", "room", "from_session", "from_agent",
              postgresql_where=text("from_session IS NOT NULL"),
              sqlite_where=text("from_session IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    room: Mapped[str] = mapped_column(String(64), nullable=False)
    message_id: Mapped[str] = mapped_column(String(128), nullable=False)
    from_agent: Mapped[str] = mapped_column(String(64), nullable=False)
    from_session: Mapped[str | None] = mapped_column(String(128), nullable=True)
    to_agent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    in_reply_to: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="info")
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


_STATUSES_SQL = ", ".join(f"'{status}'" for status in STATUSES)
_NOT_FINAL = "status NOT IN ('done', 'cancelled')"


class RoomTaskRow(Base):
    """Каждый новый захват увеличивает fencing_token — устаревший держатель отвергается."""
    public_number: Mapped[int | None] = query_expression()
    __tablename__ = "room_tasks"
    __table_args__ = (
        CheckConstraint("priority BETWEEN 0 AND 3", name="ck_room_tasks_priority"),
        CheckConstraint(f"status IN ({_STATUSES_SQL})", name="ck_room_tasks_status"),  # миграция 149
        # миграция 134: открытые по комнате и статусу, держатель, проект, waiting_until
        Index("ix_room_tasks_room_status", "room", "status",
              postgresql_where=text(_NOT_FINAL), sqlite_where=text(_NOT_FINAL)),
        Index("ix_room_tasks_holder", "lease_holder",
              postgresql_where=text("lease_holder IS NOT NULL"),
              sqlite_where=text("lease_holder IS NOT NULL")),
        Index("ix_room_tasks_project", "room", "project",
              postgresql_where=text("project IS NOT NULL"), sqlite_where=text("project IS NOT NULL")),
        Index("ix_room_tasks_waiting_until", "waiting_until",
              postgresql_where=text("waiting_until IS NOT NULL"),
              sqlite_where=text("waiting_until IS NOT NULL")),
    )

    room: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    lease_holder: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    paths: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=2)
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    next_action: Mapped[str | None] = mapped_column(Text, nullable=True)
    refs: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list)
    holder_session: Mapped[str | None] = mapped_column(String(128), nullable=True)
    holder_account: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_progress_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_progress_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_checkpoint_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    pending_handoff_to: Mapped[str | None] = mapped_column(String(64), nullable=True)
    estimate_hours: Mapped[float | None] = mapped_column(Double, nullable=True)
    plan_start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    plan_end: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    project: Mapped[str | None] = mapped_column(String(64), nullable=True)
    depends_on: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list)
    auto_pickup: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    waiting_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    waiting_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    waiting_decision_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    responsible: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # экземпляр и эпоха держателя (миграция 067); NULL — аренда старого клиента без instance
    holder_instance: Mapped[str | None] = mapped_column(String(64), nullable=True)
    holder_epoch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # последнее обращение держателя (миграция 123): продления аренды в журнал не пишутся
    holder_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # видят только владелец, Дуэт и DOT (миграция 124); NULL — строка старого кода, решает проект
    personal: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    # шаги большой работы внутри карточки (миграция 161): [{text, done, ref?}], ведёт исполнитель
    steps: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list, server_default=text("'[]'"))
    # миграция 165: ТЗ отдельно от следующего шага, меняет его только PM
    brief: Mapped[str | None] = mapped_column(Text, nullable=True)
    # миграция 165: [{task_id, kind: related|duplicate}], «блокирует» живёт в depends_on
    links: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list, server_default=text("'[]'"))

    @validates("next_action")
    def _first_text_is_the_brief(self, _key: str, value: str | None) -> str | None:
        """Первый текст карточки это её ТЗ. Дальше шаг меняется сколько угодно, ТЗ остаётся."""
        loaded = self.__dict__
        if sa_inspect(self).persistent and not {"brief", "next_action"} <= loaded.keys():
            return value  # строка не прочитана: ленивое чтение здесь невозможно
        if not loaded.get("brief") and (text := loaded.get("next_action") or value):
            self.brief = text
        return value

    @validates("project")
    def _private_project_marks(self, _key: str, project: str | None) -> str | None:
        """Попадание в личный проект ставит отметку. Уход из него отметку не снимает."""
        if private_project(project):
            self.personal = True
        return project


class RoomSingletonRow(Base):
    """Строка лидерства диспетчера (миграция 060). B1 только описывает таблицу: писать её начнёт B2."""
    __tablename__ = "room_singletons"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_run: Mapped[str] = mapped_column(String(64), nullable=False)
    epoch: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class RoomCursorRow(Base):
    __tablename__ = "room_cursors"

    agent: Mapped[str] = mapped_column(String(64), primary_key=True)
    room: Mapped[str] = mapped_column(String(64), primary_key=True)
    consumer: Mapped[str] = mapped_column(String(64), primary_key=True, default="default")
    last_message_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


EVENT_KINDS = (
    "created", "claimed", "progress", "heartbeat", "paused", "resumed", "review", "blocked",
    "unblocked", "question", "answered", "ack_answer", "handoff_offer", "handoff_accept",
    "released", "done", "lease_expired", "watchdog_action", "waiting",
    "delegated_attestation", "metadata_updated", "cancelled",
    # миграция 060: recovered/start_approved/wait_resolved/question_closed пишет B1;
    # rebind и run_unverified зарезервированы за PR-C1
    "recovered", "start_approved", "wait_resolved", "rebind", "run_unverified",
    "question_closed",
    # миграция 076 (Офис v2 E4): боевые оферы; SLA считает только offer_accepted
    "offer_sent", "offer_declined", "offer_expired", "offer_withdrawn", "offer_accepted",
    # миграция 086: приём входящих — падение CI привязано к карточке
    "ci_failed", "qa_required", "qa_submitted", "qa_running", "qa_fallback", "qa_passed", "qa_rejected", "qa_deployed",
)
_KINDS_SQL = ", ".join(f"'{k}'" for k in EVENT_KINDS)
_SOURCE_KINDS_SQL = ", ".join(f"'{k}'" for k in SOURCE_KINDS)


class RoomTaskEventRow(Base):
    """Append-only audit trail for a task."""
    __tablename__ = "room_task_events"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_KINDS_SQL})", name="ck_room_task_events_kind"),
        CheckConstraint(f"source_kind IS NULL OR source_kind IN ({_SOURCE_KINDS_SQL})",
                        name="ck_room_task_events_source_kind"),
        Index("ix_room_task_events_task", "room", "task_id", "id"),
        Index("ix_room_task_events_kind_at", "kind", "at"),
        Index("ix_room_task_events_at", "at"),
    )

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    room: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    agent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session: Mapped[str | None] = mapped_column(String(128), nullable=True)
    account: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fencing_token: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    data: Mapped[dict[str, Any] | None] = mapped_column(JsonType, nullable=True)
    # NULL = строка до 079 или писатель вне контекста writing_as (см. room/source_kind)
    source_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)


class RoomTaskQuestionRow(Base):
    __tablename__ = "room_task_questions"
    __table_args__ = (
        CheckConstraint("status IN ('open', 'answered', 'acked', 'withdrawn')",
                        name="ck_room_task_questions_status"),
        Index("ix_room_task_questions_open", "room", "task_id",
              postgresql_where=text("status = 'open'")),
    )

    qid: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    room: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    asked_by: Mapped[str] = mapped_column(String(64), nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    asked_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    acked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ack_by: Mapped[str | None] = mapped_column(String(64), nullable=True)


class RoomTaskAnswerRow(Base):
    __tablename__ = "room_task_answers"

    id: Mapped[int] = mapped_column(BigIntPk, primary_key=True, autoincrement=True)
    qid: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("room_task_questions.qid"), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    answered_by: Mapped[str] = mapped_column(String(64), nullable=False)
    answered_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())


class WatchdogStateRow(Base):
    __tablename__ = "watchdog_state"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class StallBoardRow(Base):
    """Пульт зависших задач в Telegram (миграция 063): одно сообщение, правится на месте."""
    __tablename__ = "stall_board"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    rev: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    current_room: Mapped[str | None] = mapped_column(String(64), nullable=True)
    current_task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="ask")
    skipped: Mapped[list[Any]] = mapped_column(JsonType, nullable=False, default=list)
    rendered: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

from vera_shared.db import models_room_events  # noqa: E402

# Импорт ради регистрации таблиц MCP Events в общей metadata комнаты.
_ROOM_EVENT_MODELS = models_room_events

from vera_shared.db import models_office  # noqa: E402

_OFFICE_MODELS = models_office
