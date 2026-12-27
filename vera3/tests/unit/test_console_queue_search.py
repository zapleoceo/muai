from __future__ import annotations

from datetime import datetime

import pytest
from console_kit import client, console_app
from dashboard.console import queue_search
from dashboard.queue_search_repo import search_page
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.full_brief import ACTION, WRITER, card_step


@pytest.mark.asyncio
async def test_search_covers_active_and_archive_and_pages_by_the_same_matches() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    at = datetime(2026, 12, 26)
    long_brief = "Длинное описание " + "ж" * 2000 + " концевая фраза"
    try:
        async with engine.begin() as db:
            await db.run_sync(RoomTaskRow.__table__.create)
            await db.run_sync(RoomTaskEventRow.__table__.create)
        async with async_sessionmaker(engine)() as db:
            db.add_all([
                RoomTaskRow(room="main", task_id="a", title="Оплата 100%", status="open",
                            created_by="dot", next_action=card_step(long_brief), updated_at=at),
                RoomTaskRow(room="main", task_id="b", title="Архив", status="done",
                            created_by="dot", note="Оплата 100%; password=example-hidden-value", updated_at=at),
                RoomTaskRow(room="main", task_id="c", title="Оплата 100%", status="cancelled",
                            created_by="dot", updated_at=at),
                RoomTaskRow(room="other", task_id="a", title="Оплата 1000", status="in_progress",
                            created_by="dot", next_action="Обновлённое описание", updated_at=at),
                RoomTaskEventRow(room="main", task_id="a", kind="metadata_updated", agent=WRITER,
                                 source_kind="service", data={"action": ACTION}, text=long_brief),
                RoomTaskEventRow(room="other", task_id="a", kind="metadata_updated", agent=WRITER,
                                 source_kind="service", data={"action": ACTION}, text=long_brief),
                RoomTaskEventRow(room="main", task_id="b", kind="metadata_updated", agent="owner",
                                 data={"owner_note_id": "example"}, text="Уточнение владельца"),
            ])
            await db.commit()

            terms = ("оПЛАТА", "100%")
            total, page = await search_page(db, terms, None, 1)
            assert (total, page) == (3, [(at, "main", "a"), (at, "main", "b")])
            third = (at, "main", "c")
            assert await search_page(db, terms, page[0], 1) == (3, [page[1], third])
            assert await search_page(db, terms, page[1], 1) == (3, [third])
            assert await search_page(db, terms, third, 1) == (3, [])
            assert await search_page(db, ("концевая",), None, 10) == (1, [page[0]])
            assert await search_page(db, ("Уточнение",), None, 10) == (1, [page[1]])
            assert await search_page(db, ("example-hidden-value",), None, 10) == (0, [])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_search_uses_owner_board_and_archive_scope(sqlite_db, monkeypatch):
    monkeypatch.setattr(queue_search, "COMPLETED_PAGE_SIZE", 1)
    async with sqlite_db() as db:
        db.add_all([
            RoomTaskRow(room="main", task_id="active", title="Поиск 100%", status="open", created_by="dot"),
            RoomTaskRow(room="main", task_id="old", title="Архив", status="done", created_by="dot",
                        note="Поиск 100%", updated_at=datetime(2020, 1, 1)),
            RoomTaskRow(room="other", task_id="old", title="Поиск 100%", status="cancelled",
                        created_by="dot", updated_at=datetime(2022, 1, 1)),
            RoomTaskRow(room="other", task_id="active", title="Другая задача", status="open", created_by="dot"),
            RoomTaskRow(room="other", task_id="completed", title="Завершённая задача", status="done",
                        created_by="dot", updated_at=datetime(2022, 1, 1)),
            *(RoomTaskRow(room="main", task_id=f"newer-{i}", title="Другое", status="done",
                          created_by="dot", updated_at=datetime(2021, 1, 1)) for i in range(510)),
        ])
    url = "/console/api/queue/search"
    app = console_app()
    async with client(app, signed_in=False) as c:
        for route in ("board", "completed", "search"):
            response = await c.get(f"/console/api/queue/{route}", params={"q": "Поиск 100%"})
            assert response.status_code == 401
            assert response.json() == {"detail": "unauthorized"}
    async with client(app) as c:
        board = (await c.get("/console/api/queue/board")).json()
        assert {(i["room"], i["task_id"]) for i in board["items"] if i["board_stage"] == "new"} == {
            ("main", "active"), ("other", "active"),
        }
        archive = (await c.get("/console/api/queue/completed")).json()
        assert (archive["items"][0]["room"], archive["items"][0]["task_id"]) == ("other", "completed")
        assert (await c.get(url, params={"q": "Поиск\x00"})).status_code == 422
        params = {"q": "ПОИСК 100%"}
        first = (await c.get(url, params=params)).json()
        assert first["total"] == 3
        assert [(i["room"], i["task_id"], i["board_stage"]) for i in first["items"]] == [
            ("main", "active", "new"),
        ]
        second = (await c.get(url, params={**params, "before": first["next"]})).json()
        assert second["total"] == 3
        assert [(i["room"], i["task_id"], i["board_stage"]) for i in second["items"]] == [
            ("other", "old", "done"),
        ]
        assert second["items"][0]["state"] == "cancelled"
        third = (await c.get(url, params={**params, "before": second["next"]})).json()
        assert third["total"] == 3 and third["next"] is None
        assert [(i["room"], i["task_id"], i["board_stage"]) for i in third["items"]] == [("main", "old", "done")]
