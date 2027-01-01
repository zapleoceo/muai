"""Приём почты на живом Postgres: миграция 086 повторяема, CHECK видов событий знает
ci_failed, два параллельных прохода над одним письмом дают одно событие и одну побудку."""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy import text as sa_text
from vera_shared.db.models_console import ConsoleStudioItemRow as Receipt

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
MIGRATION = Path(__file__).resolve().parents[2] / "infra" / "migrations" / \
    "086_office_mail_intake.sql"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


def _statements(path: Path) -> list[str]:
    body = "\n".join(ln.split("--", 1)[0] for ln in path.read_text(encoding="utf-8").splitlines())
    return [s.strip() for s in body.split(";")
            if s.strip() and s.strip().upper() not in ("BEGIN", "COMMIT")
            and not s.strip().upper().startswith("SET LOCAL")]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("OFFICE_MAIL_INTAKE", "on")
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", "me@example.com")
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def test_migration_086_is_idempotent_and_allows_ci_failed(pg_db):
    from vera_shared.db.engine import get_engine

    async with get_engine().begin() as conn:
        await conn.execute(sa_text("DROP TABLE office_mail_items"))
        await conn.execute(sa_text("DROP TABLE office_mail_cursor"))
        await conn.execute(sa_text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version text PRIMARY KEY, note text, applied_at timestamp DEFAULT now())"))
        for _ in range(2):
            for stmt in _statements(MIGRATION):
                await conn.execute(sa_text(stmt))
        tables = set((await conn.execute(sa_text(
            "SELECT tablename FROM pg_tables WHERE tablename LIKE 'office_mail_%'"))).scalars())
        check = (await conn.execute(sa_text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'ck_room_task_events_kind' "
            "AND conrelid = 'room_task_events'::regclass"))).scalar_one()
        applied = (await conn.execute(sa_text(
            "SELECT count(*) FROM schema_migrations WHERE version = '086_office_mail_intake'"
        ))).scalar_one()
    assert tables == {"office_mail_cursor", "office_mail_items"}
    assert "'ci_failed'" in check and "'offer_accepted'" in check and applied == 1


async def test_orphan_green_rerun_repairs_receipt_without_dispatch(pg_db, monkeypatch):
    from office_mail_fake import SHA, FakeGithub, add_mail, run_body
    from vera_shared.db.models import EventRow
    from vera_shared.db.models_office_mail import OfficeMailItemRow
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.office.mail_intake import (
        ci_mark_proof,
        ci_pending_green,
        ci_service,
    )
    from vera_shared.room import tasks
    from vera_shared.timeutil import utc_naive_now

    monkeypatch.setenv("GMAIL_MARK_READ", "on")
    monkeypatch.delenv("GMAIL_MARK_READ_EXACT", raising=False)
    monkeypatch.setattr(ci_pending_green, "_last", {})
    github = FakeGithub()
    callbacks = []
    await add_mail(pg_db, 1, "old")
    await ci_service.run_once(github.transport(), on_bound=callbacks.append)
    github.runs[21] = run_body(21)
    event_id = await add_mail(pg_db, 21, "failure")
    key = f"ci:zapleoceo/muai:21:1:{SHA}"
    await ci_service.run_once(github.transport(), on_bound=callbacks.append)
    await tasks.open_task(room="main", task_id="shipped", agent="acer", title="fix", paths=None,
                          refs=[{"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/191"}])
    async with pg_db() as s:
        item = await s.get(OfficeMailItemRow, key)
        assert item.reason == "branch_without_card"
        item.created_at = utc_naive_now() - timedelta(minutes=6)
        event = await s.get(EventRow, event_id)
        event.triage_status = "done"
        event.received_at = event.occurred_at = utc_naive_now()
        card = await s.get(RoomTaskRow, ("main", "shipped"))
        card.status, card.project = "done", "muai"
    github.attempts[21, 1] = run_body(21)
    github.runs[21] = github.newest = run_body(21, "success", attempt=2)
    await ci_service.run_once(github.transport(), on_bound=callbacks.append)
    await ci_service.run_once(github.transport(), on_bound=callbacks.append)
    async with pg_db() as s:
        item = await s.get(OfficeMailItemRow, key)
        receipt = await s.get(Receipt, ("inbox_receipt", str(event_id)))
        assert ci_mark_proof.valid(item.data, key, item.reason)
        assert item.task_ids == receipt.body["task_ids"] == ["shipped"]
        assert receipt.body["ci_reason"] == "superseded_by_green"
        assert not list(await s.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "ci_failed")))
        assert len(list(await s.scalars(select(RoomTaskRow)))) == 1
    assert callbacks == [event_id]


async def test_two_parallel_passes_write_one_event_and_one_wake(pg_db):
    from office_mail_fake import SHA, FakeGithub, add_mail, run_body
    from vera_shared.db.models_office_mail import OfficeMailItemRow
    from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
    from vera_shared.office.mail_intake import ci_service
    from vera_shared.room import tasks
    from vera_shared.timeutil import utc_naive_now

    github = FakeGithub()
    await add_mail(pg_db, 1, "old", meta={"from": "x@y", "subject": "old"})
    await ci_service.run_once(github.transport())
    await tasks.open_task(room="main", task_id="fix-191", agent="acer", title="fix", paths=None,
                          refs=[{"kind": "url",
                                 "ref": "https://github.com/zapleoceo/muai/pull/191"}])
    async with pg_db() as s:
        row = await s.get(RoomTaskRow, ("main", "fix-191"))
        row.status, row.lease_holder, row.fencing_token = "in_progress", "claude", 2
        row.lease_until = utc_naive_now() + timedelta(minutes=30)
    github.runs[21] = run_body(21)
    await add_mail(pg_db, 21, "foreign", repo="someone/else")
    first = await add_mail(pg_db, 21, "g21")
    copy = await add_mail(pg_db, 21, "g21-copy")
    await asyncio.gather(*(ci_service.run_once(github.transport()) for _ in range(3)))
    async with pg_db() as s:
        events = (await s.execute(select(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == "ci_failed"))).scalars().all()
        msgs = (await s.execute(select(RoomMessageRow).where(
            RoomMessageRow.from_agent == "intake"))).scalars().all()
        items = (await s.execute(select(OfficeMailItemRow))).scalars().all()
        receipts = (await s.scalars(select(Receipt).where(Receipt.kind == "inbox_receipt"))).all()
    assert {r.id for r in receipts} == {str(first), str(copy)}
    assert all(r.body["task_ids"] == ["fix-191"] and r.body["ci_key"] == f"ci:zapleoceo/muai:21:1:{SHA}"
               for r in receipts)
    assert [e.task_id for e in events] == ["fix-191"]
    assert [m.to_agent for m in msgs] == ["claude"]
    assert [i.decision for i in items] == ["notified"]
    assert items[0].event_id is items[0].source_key is None
    assert items[0].data["ci_facts"]["sha"] == SHA



async def test_parallel_new_failure_has_one_pm_preparation(pg_db):
    from office_mail_fake import FakeGithub, add_mail, run_body
    from vera_shared.db.models_office_mail import OfficeMailItemRow
    from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
    from vera_shared.office.mail_intake import ci_service

    github = FakeGithub()
    await add_mail(pg_db, 1, "old", meta={"from": "x@y", "subject": "old"})
    await ci_service.run_once(github.transport())
    github.runs[23] = {**run_body(23), "event": "push", "head_branch": "master"}
    await add_mail(pg_db, 23, "first")
    await add_mail(pg_db, 23, "copy")
    await asyncio.gather(*(ci_service.run_once(github.transport()) for _ in range(3)))
    async with pg_db() as s:
        [card] = list(await s.scalars(select(RoomTaskRow)))
        [item] = list(await s.scalars(select(OfficeMailItemRow)))
        [pm] = list(await s.scalars(select(Receipt).where(Receipt.kind == "office_pm")))
        [failure] = list(await s.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "ci_failed")))
        assert (card.created_by, card.responsible, card.auto_pickup, card.lease_holder) == ("intake", "PM", False, None)
        assert pm.id == failure.task_id == card.task_id and item.task_ids == [card.task_id]
        assert pm.body["ci_event_id"] == failure.id and pm.body["estimate_pending"]
        assert item.decision == "card_opened"
        assert not list(await s.scalars(select(RoomMessageRow)))
