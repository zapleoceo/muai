"""Migration 162 removes the barrier, preserves work and can be rolled back."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from sqlalchemy import text

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Postgres and RUN_INTEGRATION_TESTS=1 required"),
    pytest.mark.asyncio,
]
MIGRATIONS = Path(__file__).resolve().parents[2] / "infra/migrations"
VERSION = "163_remove_recovery_hold"


async def _apply(db, path: Path) -> None:
    body = "\n".join(line for line in path.read_text().splitlines()
                     if not line.lstrip().startswith(("--", "\\")))
    for statement in body.split(";"):
        if statement.strip().upper() not in ("", "BEGIN", "COMMIT"):
            await db.execute(text(statement))


async def _present(db) -> bool:
    return bool(await db.scalar(text(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = 'room_tasks' AND column_name = 'recovery_hold'")))


async def test_remove_hold_is_idempotent_preserves_card_and_rolls_back(pg_db) -> None:
    from vera_shared.db.models_room import RoomTaskRow

    async with pg_db() as db:
        await db.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())"))
        await db.execute(text(
            "ALTER TABLE room_tasks ADD COLUMN IF NOT EXISTS recovery_hold "
            "boolean NOT NULL DEFAULT false"))
        db.add(RoomTaskRow(room="main", task_id="held", created_by="owner",
                           status="blocked", note="Сохранить результат", steps=[{"text": "Продолжить"}]))
        await db.flush()
        await db.execute(text("UPDATE room_tasks SET recovery_hold = true WHERE task_id = 'held'"))
        for _ in range(2):
            await _apply(db, MIGRATIONS / f"{VERSION}.sql")
        assert not await _present(db)
        card = await db.get(RoomTaskRow, ("main", "held"))
        assert card.status == "blocked" and card.note == "Сохранить результат"
        assert card.steps == [{"text": "Продолжить"}]
        assert await db.scalar(text(
            "SELECT count(*) FROM schema_migrations WHERE version = :version"), {"version": VERSION}) == 1
        await _apply(db, MIGRATIONS / "rollback" / f"{VERSION}.down.sql")
        assert await _present(db)
        assert await db.scalar(text("SELECT recovery_hold FROM room_tasks WHERE task_id = 'held'")) is False
        await _apply(db, MIGRATIONS / f"{VERSION}.sql")
        assert not await _present(db)
