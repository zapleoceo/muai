"""The argument `batch` over real MCP calls, with the long and the short tool."""
from __future__ import annotations

import pytest
from test_office_batch_queue import PR, _add, coder, on  # noqa: F401
from test_office_self_pickup import _card
from test_short_tools import office  # noqa: F401

pytestmark = pytest.mark.asyncio


async def _cards(db):
    await _add(db, *(_card(f"a{n}", refs=PR, title=f"Card {n}", paths=["a.py"]) for n in (1, 2, 3)))


async def test_a_batch_is_led_with_the_short_tools(sqlite_db, office, on) -> None:  # noqa: F811
    async with office() as o:
        me = {"instance": await o.enter("claude", session="Laptop", computer="Acer")}
        await _cards(sqlite_db)
        taken = await o.call("claude", "task_next", **me, batch=3)
        cards = {card["task_id"]: card for card in taken["batch"]["cards"]}
        assert list(cards) == ["a1", "a2", "a3"] and taken["task"]["task_id"] == "a1"
        assert cards["a3"]["state"] == "waiting" and cards["a3"]["after"] == ["a1", "a2"]
        assert [task["title"] for task in taken["batch"]["tasks"]] == ["Card 2", "Card 3"]
        assert (await o.call("claude", "task_next", **me, batch=3))["batch"] == taken["batch"]

        def of(key):
            return {**me, "task_id": key, "fencing_token": cards[key]["fencing_token"]}

        assert "сначала a1" in await o.refused("claude", "task_update", **of("a3"), progress="Early")
        await o.call("claude", "task_finish", **of("a2"), status="open", note="Не мой профиль")
        await o.call("claude", "task_finish", **of("a1"), owner_result="Поправлен отчёт, теперь суммы сходятся.")
        rest = await o.call("claude", "task_next", **me, batch=3)
        assert rest["task"]["task_id"] == "a3" and [card["after"] for card in rest["batch"]["cards"]] == [[]]


async def test_the_long_tool_gives_the_texts_of_the_others(sqlite_db, office, on) -> None:  # noqa: F811
    async with office() as o:
        me = {"instance": await o.enter("claude", session="Laptop", computer="Acer")}
        await _cards(sqlite_db)
        one = await o.call("claude", "room_task_next", **me, additional=True, batch=3)
        assert one["task"]["task_id"] == "a1" and "batch" not in one  # additional takes one card, as before
        await o.call("claude", "room_task_release", **me, task_id="a1", fencing_token=1, status="open")
        taken = await o.call("claude", "room_task_next", **me, batch=2)
        assert [task["task_id"] for task in taken["batch"]["tasks"]] == ["a2"]
        assert taken["batch"]["tasks"][0]["fencing_token"] == 1 and "access_guide" in taken["task"]
