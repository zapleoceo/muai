"""Шаги внутри карточки: исполнитель пишет, меняет и отмечает их сам, а закрытию они не мешают."""
from __future__ import annotations

import pytest
from test_mcp_room_tools import CLAUDE
from test_short_tools import CARD, office  # noqa: F401
from vera_mcp import room_task_tools
from vera_shared.room import task_progress

pytestmark = pytest.mark.asyncio
PLAN = ["Колонка и миграция", {"text": "Инструменты", "done": True, "ref": "https://github.com/zapleoceo/muai/pull/7"},
        {"text": " Пульт "}]
LINE = "short-1 | Card | in_progress | Laptop | Review the draft"


async def holding(o) -> dict:
    me = {"instance": await o.enter("claude", session="Laptop")}
    await o.call("claude", "task_open", **me, **CARD)
    taken = await o.call("claude", "task_claim", **me, task_id="short-1")
    return {**me, "task_id": "short-1", "fencing_token": taken["task"]["fencing_token"]}


async def changes() -> list[dict]:
    log = await task_progress.history(room="main", task_id="short-1", since_id=None, limit=50)
    return [event["data"] for event in log if event["kind"] == "metadata_updated" and "steps" in (event["data"] or {})]


async def test_a_card_without_steps_answers_as_before(office):  # noqa: F811
    async with office() as o:
        held = await holding(o)
        me = {"instance": held["instance"]}
        assert (await o.call("claude", "task_list", **me))["tasks"] == [LINE]
        assert "steps" not in (await o.call("claude", "task_get", **me, task_id="short-1"))["task"]
        assert "steps" not in await o.call("claude", "task_update", **held, progress="Read it")
        assert (await o.call("claude", "hello", model="fixture-1", resume=held["instance"]))["my_tasks"] == [LINE]
    assert await changes() == []


async def test_steps_are_written_read_ticked_and_replaced(office):  # noqa: F811
    async with office() as o:
        held = await holding(o)
        me = {"instance": held["instance"]}
        written = await o.call("claude", "task_update", **held, steps=PLAN)
        assert written["steps"] == "1/3"
        stored = [{"text": "Колонка и миграция", "done": False},
                  {"text": "Инструменты", "done": True, "ref": "https://github.com/zapleoceo/muai/pull/7"},
                  {"text": "Пульт", "done": False}]
        assert (await o.call("claude", "task_get", **me, task_id="short-1"))["task"]["steps"] == stored
        assert (await o.call("claude", "task_claim", **me, task_id="short-1"))["task"]["steps"] == stored
        for listed in ({}, {"queue": "mine"}, {"queue": "all"}):
            assert (await o.call("claude", "task_list", **me, **listed))["tasks"] == [LINE + " | шаги 1/3"]

        assert (await o.call("claude", "task_update", **held, step_done=1))["steps"] == "2/3"
        assert (await o.call("claude", "task_update", **held, steps=PLAN))["steps"] == "1/3"  # отметку можно снять
        shorter = await o.call("claude", "task_update", **held, steps=["Один шаг", "Второй"], step_done=2,
                               progress="Перестроил список")
        assert shorter["steps"] == "1/2"
        assert (await o.call("claude", "task_update", **held, steps=[]))["ok"]
        assert (await o.call("claude", "task_list", **me))["tasks"] == [LINE]
    assert [data["steps"] for data in await changes()] == ["1/3", "2/3", "1/3", "1/2", "0/0"]


async def test_an_unchanged_list_writes_no_event_and_a_wrong_one_writes_nothing(office):  # noqa: F811
    async with office() as o:
        held = await holding(o)
        await o.call("claude", "task_update", **held, steps=PLAN)
        await o.call("claude", "task_update", **held, steps=PLAN, extend_seconds=600)
        assert len(await changes()) == 1
        for wrong in ({"steps": [{"text": ""}]}, {"steps": [{"text": "a", "state": "done"}]},
                      {"steps": [{"text": "a", "done": "yes"}]}, {"step_done": 4}):
            text = await o.refused("claude", "task_update", **held, **wrong)
            assert "invalid_request" in text and "поля карточки" in text, text
        stranger = {**held, "instance": await o.enter("codex", session="Other")}
        assert await o.refused("codex", "task_update", **stranger, steps=["Чужой шаг"])
        again = await o.call("claude", "hello", model="fixture-1", resume=held["instance"])
        assert again["my_tasks"] == [LINE + " | шаги 1/3"]
    assert len(await changes()) == 1


async def test_a_card_with_open_steps_closes_as_done(office):  # noqa: F811
    async with office() as o:
        held = await holding(o)
        me = {"instance": held["instance"]}
        await o.call("claude", "task_update", **held, steps=PLAN)
        finished = await o.call("claude", "task_finish", **held, owner_result="Черновик проверен.", note="PR 1")
        assert finished == {"ok": True, "status": "done", "next": "task_next"}
        [line] = (await o.call("claude", "task_list", **me, status="done"))["tasks"]
        assert line.startswith("short-1 | Card | done | ") and line.endswith(" | шаги 1/3")


async def test_the_old_update_tool_writes_the_same_list(office):  # noqa: F811
    async with office() as o:
        held = await holding(o)
        token = held["fencing_token"]
        done = await room_task_tools.room_task_update("short-1", token, CLAUDE, instance=held["instance"],
                                                      steps=["Первый", "Второй"], step_done=2)
        assert done["task"]["steps"] == [{"text": "Первый", "done": False}, {"text": "Второй", "done": True}]
        state = await room_task_tools.room_task_state("short-1", token, CLAUDE, state="paused", reason="Жду ответа",
                                                      instance=held["instance"])
        assert state["task"]["steps"] == done["task"]["steps"]
        [listed] = (await room_task_tools.room_tasks())["tasks"]
        assert listed["steps"] == done["task"]["steps"]
