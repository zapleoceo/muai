"""Таблицы Финансиста (миграция 108): журнал прогонов, предложения владельцу, память о разобранном."""
from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Column,
    ColumnElement,
    DateTime,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    case,
    text,
)
from vera_shared.db.models import JsonType

metadata = MetaData()
_ID = BigInteger().with_variant(Integer(), "sqlite")

runs_table = Table(
    "financier_runs", metadata,
    Column("id", _ID, primary_key=True, autoincrement=True),
    Column("kind", String(16), nullable=False),
    Column("started_at", DateTime, nullable=False),
    Column("finished_at", DateTime, nullable=False),
    Column("status", String(16), nullable=False),
    Column("summary", JsonType, nullable=False),
    Column("model", String(120)),
    Column("error_kind", String(64)),
)

# Предложение — не запись денежного факта: применяет его владелец. (kind, key) уникальны навсегда,
# поэтому отклонённое владельцем не появляется снова. Частичные индексы: одна операция — не больше
# одного платежа плана, один платёж — не больше одной операции, один чек — не больше одной операции.
_LIVE = "status <> 'rejected'"
suggestions_table = Table(
    "financier_suggestions", metadata,
    Column("id", _ID, primary_key=True, autoincrement=True),
    Column("kind", String(16), nullable=False),
    Column("key", String(200), nullable=False),
    Column("tx_id", BigInteger),
    Column("target_id", BigInteger),
    Column("payload", JsonType, nullable=False),
    Column("confidence", Float),
    Column("status", String(12), nullable=False, server_default="open"),
    Column("created_at", DateTime, nullable=False),
    Column("decided_at", DateTime),
    Column("decided_by", String(64)),
    Index("ux_financier_suggestions_key", "kind", "key", unique=True),
    Index("ux_financier_suggestions_plan_tx", "tx_id", unique=True,
          postgresql_where=text(f"kind = 'plan_paid' AND {_LIVE}"), sqlite_where=text(f"kind = 'plan_paid' AND {_LIVE}")),
    Index("ux_financier_suggestions_plan_item", "target_id", unique=True,
          postgresql_where=text(f"kind = 'plan_paid' AND {_LIVE}"), sqlite_where=text(f"kind = 'plan_paid' AND {_LIVE}")),
    Index("ux_financier_suggestions_receipt", "target_id", unique=True,
          postgresql_where=text(f"kind = 'event_link' AND {_LIVE}"),
          sqlite_where=text(f"kind = 'event_link' AND {_LIVE}")),
)

# Строку закрыл код, а не владелец: её сменила следующая ревизия или спрашивать стало не о чем. В базе она тоже
# `rejected`, другого статуса миграция 108 не допускает, поэтому решение читается только через `decision`.
REVISION = "financier:revision"
CLOSED = "closed"


def decision() -> ColumnElement[str]:
    """Статус предложения для чтения: `rejected` — только отказ владельца, закрытое кодом — `closed`."""
    t = suggestions_table.c
    return case((t.decided_by == REVISION, CLOSED), else_=t.status)


def refused_by_owner() -> ColumnElement[bool]:
    return decision() == "rejected"


seen_table = Table(
    "financier_seen", metadata,
    Column("subject", String(64), primary_key=True),
    Column("fingerprint", String(64), nullable=False),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("outcome", String(16), nullable=False),
    Column("updated_at", DateTime, nullable=False),
)
