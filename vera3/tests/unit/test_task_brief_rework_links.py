"""ТЗ хранится отдельно от шага, готовая карточка возвращается на доработку, связи видны с обеих сторон."""
from __future__ import annotations

import pytest
from console_kit import client, console_app, seed_tasks
from sqlalchemy import select
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import delivered
from vera_shared.office.executors.broker_prompt import (
    BRIEF_RULE,
    COMMENTS_RULE,
    task_prompt,
)
from vera_shared.office.executors.broker_repo import OfferedTask
from vera_shared.room import tasks
from vera_shared.room.rework import MARK
from vera_shared.room.task_errors import StaleLease
from vera_shared.room.task_links import validate_links
from vera_shared.room.task_open import open_task

pytestmark = pytest.mark.asyncio
ORDER = "Заменить виджет схемой.\nКоридоры выше."


async def _open(task_id: str, step: str = ORDER) -> None:
    await open_task(room="main", task_id=task_id, agent="dot", title=task_id, paths=None, project="muai",
                    next_action=step, responsible="claude", auto_pickup=True)


async def _row(sqlite_db, task_id: str) -> RoomTaskRow:
    async with sqlite_db() as db:
        return await db.get(RoomTaskRow, ("main", task_id))


async def _done(task_id: str, **extra) -> int:
    taken = await tasks.claim(room="main", task_id=task_id, agent="claude", lease_seconds=900)
    await tasks.release(room="main", task_id=task_id, agent="claude", fencing_token=taken["fencing_token"],
                        status="done", note="готово", **extra)
    return taken["fencing_token"]


async def _number(sqlite_db, task_id: str) -> int:
    async with sqlite_db() as db:
        return await db.scalar(select(RoomTaskEventRow.id).where(RoomTaskEventRow.task_id == task_id)
                               .order_by(RoomTaskEventRow.id).limit(1))


async def test_new_step_and_release_mark_keep_the_brief(sqlite_db):
    await _open("T-a")
    taken = await tasks.claim(room="main", task_id="T-a", agent="claude", lease_seconds=900)
    updated = await tasks.update(room="main", task_id="T-a", agent="claude", fencing_token=taken["fencing_token"],
                                 next_action="Дождаться CI")
    assert updated["brief"] == ORDER and updated["next_action"] == "Дождаться CI"
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "T-a"))
        await delivered._write_step(db, row, f"{delivered.MARK}PR. Закончи остаток.")
        await db.commit()
    row = await _row(sqlite_db, "T-a")
    assert row.brief == ORDER and row.next_action.startswith(delivered.MARK)


async def test_same_text_is_not_repeated(sqlite_db):
    await _open("T-a")
    taken = await tasks.claim(room="main", task_id="T-a", agent="claude", lease_seconds=900)
    assert taken["next_action"] == ORDER and "brief" not in taken


async def test_card_from_the_previous_code_keeps_its_first_text(sqlite_db):
    """До наката или при откате строка без ТЗ: прежний текст становится ТЗ до первой правки."""
    await _open("T-a")
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "T-a"))
        row.brief = None
        await db.commit()
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "T-a"))).next_action = "Другой шаг"
        await db.commit()
    assert (await _row(sqlite_db, "T-a")).brief == ORDER


async def test_owner_comment_returns_the_same_finished_card(sqlite_db):
    await seed_tasks()
    await _open("T-a")
    await _done("T-a")
    body = {"text": "Плитка осталась широкой", "client_id": "a" * 32, "rework": True}
    async with client(console_app()) as c:
        for _ in range(2):  # повтор после обрыва второй раз карточку не трогает
            assert (await c.post("/console/api/tasks/main/T-a/notes", json=body)).status_code == 200
        again = await c.post("/console/api/tasks/main/T-a/notes", json={**body, "client_id": "b" * 32})
        assert again.status_code == 409  # уже в работе
        card = (await c.get("/console/api/tasks/main/T-a")).json()
    row = await _row(sqlite_db, "T-a")
    assert (row.status, row.auto_pickup, row.lease_holder, row.last_progress_text) == ("open", True, None, None)
    assert row.next_action == f"{MARK}: Плитка осталась широкой" and row.brief == ORDER
    assert card["brief"] == ORDER
    assert [(one["text"], one["rework"]) for one in card["comments"]] == [("Плитка осталась широкой", True)]
    assert (await tasks.claim(room="main", task_id="T-a", agent="claude", lease_seconds=900))["status"] == "in_progress"


async def test_agent_returns_a_finished_card_only_with_the_mark(sqlite_db):
    await _open("T-a")
    token = await _done("T-a")
    with pytest.raises(StaleLease):
        await tasks.release(room="main", task_id="T-a", agent="dot", fencing_token=token, status="open", note="просто так")
    back = await tasks.release(room="main", task_id="T-a", agent="dot", fencing_token=token, status="open",
                               note=f"{MARK}: владелец просит уже")
    assert back["status"] == "open" and back["brief"] == ORDER


async def test_links_are_seen_from_both_cards_and_removed(sqlite_db):
    await seed_tasks()
    await _open("T-a")
    await _open("T-b", "Вторая")
    b = await _number(sqlite_db, "T-b")
    path = "/console/api/tasks/main/T-{}"
    async with client(console_app()) as c:
        async def seen(name: str) -> list[tuple[str, str]]:
            card = (await c.get(path.format(name))).json()
            return [(one["task_id"], one["relation"]) for one in card["linked"]]

        for relation, back in (("needs", "blocks"), ("blocks", "needs"), ("related", "related"), ("duplicate", "duplicated_by")):
            link = {"number": b, "relation": relation}
            assert (await c.post(path.format("a") + "/links", json=link)).status_code == 200
            assert (await seen("a"), await seen("b")) == ([("T-b", relation)], [("T-a", back)])
            assert (await c.post(path.format("a") + "/links", json={**link, "remove": True})).status_code == 200
            assert (await seen("a"), await seen("b")) == ([], [])
        assert (await c.post(path.format("a") + "/links", json={"number": b, "relation": "needs"})).status_code == 200
        loop = await c.post(path.format("a") + "/links", json={"number": b, "relation": "blocks"})
        assert loop.status_code == 409
        for number, status in ((10**9, 404), (await _number(sqlite_db, "T-a"), 422)):
            assert (await c.post(path.format("a") + "/links", json={"number": number, "relation": "related"})).status_code == status


async def test_agent_writes_links(sqlite_db):
    await _open("T-a")
    taken = await tasks.claim(room="main", task_id="T-a", agent="claude", lease_seconds=900)
    links = [{"task_id": "T-b", "kind": "duplicate"}]
    updated = await tasks.update(room="main", task_id="T-a", agent="claude", fencing_token=taken["fencing_token"], links=links)
    assert updated["links"] == links
    for wrong in ([{"task_id": "T-a", "kind": "related"}], [{"task_id": "T-b", "kind": "blocks"}], ["T-b"]):
        with pytest.raises(ValueError):
            validate_links("T-a", wrong)


async def test_run_gets_the_brief_and_the_comments():
    task = OfferedTask("", 0, "main", "t", "muai", "Название", None, next_action="Дождаться CI", brief=ORDER,
                       comments=("Коридоры ещё выше",))
    prompt = task_prompt(task)
    assert prompt.index("Дождаться CI") < prompt.index(BRIEF_RULE) < prompt.index(ORDER) < prompt.index(COMMENTS_RULE)
    assert "Коридоры ещё выше" in prompt
    assert BRIEF_RULE not in task_prompt(OfferedTask("", 0, "main", "t", "muai", "Название", None, next_action=ORDER))
