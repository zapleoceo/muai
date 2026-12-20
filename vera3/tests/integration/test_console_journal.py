"""Journal parity and conflict-safe reversal on an isolated database."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from vera_shared.db.models_graph_entities import EntityRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.journal import audit


@pytest.mark.asyncio
async def test_journal_identity_and_undo(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test")
    monkeypatch.setenv("TOKEN_SECRET", "test")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "1")
    from dashboard.console.vera import journal
    from dashboard.journal_view import entry_html

    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("requires isolated PostgreSQL")
    db = create_async_engine(os.environ["TEST_DATABASE_URL"])
    try:
        async with db.connect() as conn, conn.begin():
            # Session-local tables shadow the schema. No reset or access to live rows.
            for table in (EntityRow.__table__, McpAuditRow.__table__):
                from sqlalchemy.schema import CreateTable
                sql = str(CreateTable(table).compile(dialect=db.dialect))
                await conn.exec_driver_sql(sql.replace("CREATE TABLE", "CREATE TEMPORARY TABLE", 1))

            @asynccontextmanager
            async def isolated():
                async with async_sessionmaker(conn, expire_on_commit=False, join_transaction_mode="create_savepoint").begin() as session:
                    yield session

            monkeypatch.setattr(journal, "get_session", isolated)
            monkeypatch.setattr(audit, "get_session", isolated)
            async with isolated() as session:
                session.add(EntityRow(id=1, name="After", type="person"))
                pk = await audit.record(session, client="test", tool="rename_entity", args={},
                                        kind="entity", target_id=1, before={"name": "Before"}, after={"name": "After"})
            old = await audit.recent_rows(80)
            page = await journal.history_page()
            assert [x["id"] for x in page["items"]] == [str(r.id) for r in old]
            assert page["items"][0]["description"] in entry_html(old[0], {})
            assert page["items"][0]["can_undo"]
            result = await journal.reverse_edit(pk)
            async with isolated() as session:
                assert await session.scalar(select(EntityRow.name)) == "Before"
            page = await journal.history_page()
            assert page["items"][0]["id"] == result["id"]
            assert page["items"][0]["original"] == str(pk)
            assert not any(item["can_undo"] for item in page["items"])
            assert (await journal.history_page(before=int(result["id"])))["items"][0]["undone"]
            assert len((await journal.history_page(audit_id=pk))["items"]) == 1
            for entry, status in ((pk, 409), (int(result["id"]), 409), (999, 404)):
                with pytest.raises(HTTPException) as exc:
                    await journal.reverse_edit(entry)
                assert exc.value.status_code == status
    finally:
        await db.dispose()
