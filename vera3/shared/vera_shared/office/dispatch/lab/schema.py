"""Stand-only schema. Never registered in the production migrations or Base."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Index, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from vera_shared.db.engine import get_engine

ROOM = "dispatch-lab"
SERVICE = "fixture_dispatch"
CHANNEL = "dispatch_lab_ready"


class _Lab(DeclarativeBase):
    pass


class Decision(_Lab):
    """One row per observed input. No text, addresses or model transcripts."""

    __tablename__ = "dispatch_lab_decisions"
    __table_args__ = (
        Index("dispatch_lab_queue", "source", "sid", postgresql_where=text("decided IS NULL")),
        Index("dispatch_lab_due", "due", postgresql_where=text("due IS NOT NULL")),
        Index("dispatch_lab_work", "work", postgresql_where=text("work IS NOT NULL")),
    )

    source: Mapped[str] = mapped_column(primary_key=True)
    sid: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    arrived: Mapped[datetime]
    decided: Mapped[datetime | None]
    outcome: Mapped[str] = mapped_column(default="queued", server_default="queued")
    work: Mapped[str | None]
    task: Mapped[str | None]
    executor: Mapped[str | None]
    due: Mapped[datetime | None]
    receipt: Mapped[str | None]
    late: Mapped[bool] = mapped_column(server_default="false")


class Position(_Lab):
    __tablename__ = "dispatch_lab_positions"

    source: Mapped[str] = mapped_column(primary_key=True)
    through: Mapped[int] = mapped_column(BigInteger, server_default="0")


def require_fixture() -> None:
    url = get_engine().url
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in {"localhost", "127.0.0.1"}
        or (url.username, url.database) not in {("fixture", "postgres"), ("vera", "vera_test")}
        or url.query
    ):
        raise ValueError("requires an isolated local test database")


# The trigger inserts the input and wakes listeners in the *writer's* transaction.
# Notifications carry no identifiers. A rollback publishes neither.
_TRIGGER = """
CREATE OR REPLACE FUNCTION dispatch_lab_enqueue() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_ARGV[0] = 'receipt' THEN
        PERFORM pg_notify('dispatch_lab_ready', 'dispatch-lab');
        RETURN NEW;
    END IF;
    INSERT INTO dispatch_lab_decisions(source, sid, arrived)
    VALUES (TG_ARGV[0], NEW.id, timezone('UTC', clock_timestamp()))
    ON CONFLICT DO NOTHING;
    IF FOUND THEN
        PERFORM pg_notify('dispatch_lab_ready', 'dispatch-lab');
    END IF;
    RETURN NEW;
END $$"""


async def install_fixture() -> None:
    """Explicit lab bootstrap, before test input. Re-running retains the journal."""
    require_fixture()
    async with get_engine().begin() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(42421001)"))
        await db.run_sync(_Lab.metadata.create_all)
        await db.execute(text(_TRIGGER))
        await db.execute(
            text("""
            CREATE OR REPLACE TRIGGER dispatch_lab_claim AFTER INSERT ON room_task_events
            FOR EACH ROW WHEN (NEW.room = 'dispatch-lab' AND NEW.kind = 'claimed')
            EXECUTE FUNCTION dispatch_lab_enqueue('receipt')
        """)
        )
        for table, source, predicate in (
            ("room_task_events", "created", "NEW.kind = 'created'"),
            (
                "room_messages",
                "message",
                "NEW.task_id IS NULL AND NEW.from_agent <> 'fixture_dispatch'",
            ),
        ):
            await db.execute(
                text(f"""
                CREATE OR REPLACE TRIGGER dispatch_lab_ready AFTER INSERT ON {table}
                FOR EACH ROW WHEN (NEW.room = 'dispatch-lab' AND {predicate})
                EXECUTE FUNCTION dispatch_lab_enqueue('{source}')
            """)
            )
            await db.execute(
                text("""
                INSERT INTO dispatch_lab_positions(source) VALUES (:src)
                ON CONFLICT DO NOTHING
            """),
                {"src": source},
            )
