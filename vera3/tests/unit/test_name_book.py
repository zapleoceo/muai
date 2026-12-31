"""Книга имён: имя переживает регистрацию, а двух одинаковых исполнителей различает их карточка."""
from __future__ import annotations

import pytest
from console_kit import client, console_app
from sqlalchemy import delete
from vera_shared.db.models_room import RoomTaskRow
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
async def test_a_session_of_two_accounts_is_nobody_without_the_account(sqlite_db):
    await register_instance(principal="claude", label="Финансы", session="shared-acer")
    await register_instance(principal="codex", label="Почта", session="shared-acer")
    async with sqlite_db() as db:
        names = await executor_names(db, utc_naive_now())
        assert await shown_name(db, "shared-acer") == "Неизвестный исполнитель"
    assert (names["claude/shared-acer"], names["codex/shared-acer"], names["shared-acer"]) == (
        "Claude, Acer: Финансы", "Codex, Acer: Почта", "Неизвестный исполнитель")


@pytest.mark.asyncio
async def test_the_title_of_a_personal_card_stays_out_of_the_name(sqlite_db):
    for key, title in (("one", "Проверить счёт"), ("two", "Записаться к врачу")):
        await tasks.claim(room="main", task_id=key, agent="claude", title=title, lease_seconds=600, session=f"claude-acer-{key}")
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "two"))).personal = True
        await db.commit()
        names = await executor_names(db, utc_naive_now())
    assert (names["claude/claude-acer-one"], names["claude/claude-acer-two"]) == ("Claude, Acer (Проверить счёт)", "Claude, Acer")
    assert "врачу" not in str(names)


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


@pytest.mark.asyncio
async def test_overview_names_do_not_scan_historical_authors(sqlite_db, monkeypatch):
    from dashboard.console import overview
    from vera_shared.office import name_book

    await register_instance(principal="claude", label="Финансы", session="claude-acer-d-411f4c74")
    await _said("claude", "claude-acer-d-411f4c74")
    await _said("codex", "codex-asus-test")
    async with sqlite_db() as db:
        expected = await executor_names(db, utc_naive_now())

    def reject(*args):
        raise AssertionError("Сводке не нужен полный список исторических авторов")

    monkeypatch.setattr(name_book, "known_names", reject)
    monkeypatch.setattr(name_book, "union", reject)
    result = await overview.overview()
    assert len(result.executors) == 2
    for person in result.executors:
        assert person.name == expected[name_book.name_key(person.agent, person.session)]
