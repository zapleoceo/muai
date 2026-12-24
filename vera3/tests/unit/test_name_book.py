"""Книга имён: имя переживает регистрацию, а двух одинаковых исполнителей различает их карточка."""
from __future__ import annotations

import pytest
from console_kit import client, console_app
from sqlalchemy import delete
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.name_book import executor_names, shown_name, tell_apart
from vera_shared.room import messages, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now


async def _said(agent: str, session: str) -> None:
    await messages.post_message(room="main", message_id=f"{agent}-{session}", from_agent=agent,
                                from_session=session, body="synthetic")


@pytest.mark.asyncio
async def test_the_name_outlives_the_registration(sqlite_db):
    await register_instance(principal="claude", label="Финансы", session="claude-acer-d-411f4c74")
    await _said("claude", "claude-acer-d-411f4c74")
    async with sqlite_db() as db:
        await db.execute(delete(RoomLeaseInstanceRow))
        await db.commit()
        names = await executor_names(db, utc_naive_now())
        assert await shown_name(db, "claude-acer-d-411f4c74") == "Claude, Acer: Финансы"
        assert await shown_name(db, "незнакомый код_2026-12-22")
    assert names["claude/claude-acer-d-411f4c74"] == names["claude-acer-d-411f4c74"] == "Claude, Acer: Финансы"


@pytest.mark.asyncio
async def test_console_serves_the_names_of_old_cards(sqlite_db):
    first = await register_instance(principal="claude", session="claude-acer-d-1a2b3c4d")
    await tasks.claim(room="main", task_id="t", agent="claude", title="Проверить счёт", lease_seconds=600,
                      instance=first["instance"], session="claude-acer-d-1a2b3c4d")
    async with client(console_app()) as c:
        names = (await c.get("/console/api/names")).json()
    assert names["claude/claude-acer-d-1a2b3c4d"] == "Claude, Acer"
    assert (names["dot"], names["claude-duet"], names["owner"]) == ("Дот", "Дуэт", "Дима")


def test_equal_names_at_work_are_told_apart_by_the_card():
    names = {"a": "Claude, Acer", "b": "Claude, Acer", "c": "Claude, Acer", "d": "Дот"}
    shown = tell_apart(names, [("a", "Проверить счёт"), ("b", "Собрать отчёт за ноябрь по всем кассам"), ("d", "Ревью")])
    assert shown == {"a": "Claude, Acer (Проверить счёт)", "b": "Claude, Acer (Собрать отчёт за ноябрь по…)",
                     "c": "Claude, Acer", "d": "Дот"}
