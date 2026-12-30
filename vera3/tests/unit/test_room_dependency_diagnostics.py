"""Only display labels explain broken dependencies. The picker still needs every dependency done."""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.attention import Attention
from vera_shared.room.dependency_facts import dependency_facts
from vera_shared.room.privacy import reading_as
from vera_shared.room.queue_checks import _deps_done
from vera_shared.room.task_attention import _dependencies, attention_map
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def card(name: str, *deps: str, state: str = "open", room: str = "main") -> RoomTaskRow:
    return RoomTaskRow(room=room, task_id=name, created_by="agent", status=state,
                       title="restricted title", depends_on=list(deps))


async def test_distinct_labels_and_only_cycle_members_are_blocked(sqlite_db: Any) -> None:
    page = [card("missing", "absent"), card("cancelled", "stopped"), card("ready", "finished"),
            card("cycle", "hidden"), card("before", "cycle"), card("self", "self")]
    async with get_session() as db:
        db.add_all([*page, card("absent", room="other"), card("stopped", state="cancelled"),
                    card("hidden", "end"), card("end", "cycle"), card("finished", "ready", state="done")])
        await db.flush()
        now = utc_naive_now()
        normal = await attention_map(db, page, now)
        assert {att.state for att in normal.values()} == {"unassigned"}
        assert [r.task_id for r in page if await _deps_done(db, r)] == ["ready"]
        display = await attention_map(db, page, now, for_display=True)
        assert display["main", "cycle"].state == "blocked"
        assert display["main", "cycle"].label_ru == display["main", "self"].label_ru == "Циклическая зависимость задач"
        assert display["main", "missing"].label_ru == "Не найдена необходимая задача"
        assert display["main", "cancelled"].label_ru == "Необходимая задача отменена"
        assert display["main", "ready"].state == "unassigned"
        assert display["main", "before"].state == "waiting"
        assert display["main", "before"].label_ru == "Ждёт завершения других задач · 1"


async def test_several_problems_have_a_stable_priority(sqlite_db: Any) -> None:
    page = [card("loop", "absent", "stopped", "back"), card("plain", "stopped", "absent")]
    async with get_session() as db:
        db.add_all([*page, card("back", "loop"), card("stopped", state="cancelled")])
        await db.flush()
        display = await attention_map(db, page, utc_naive_now(), for_display=True)
        assert display["main", "loop"].label_ru == "Циклическая зависимость задач"
        assert display["main", "plain"].label_ru == "Не найдена необходимая задача"


async def test_one_query_for_deep_off_page_chains_and_shared_branches(
    sqlite_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = [card(f"root-{i}", "left", "right") for i in range(30)]
    cards = {(row.room, row.task_id): row for row in page}
    async with get_session() as db:
        db.add_all([*page, card("left", "node-0"), card("right", "node-0"),
                    *(card(f"node-{i}", f"node-{i + 1}") for i in range(100)),
                    card("node-100", "root-0"), card("unrelated", "unrelated")])
        await db.flush()
        read = AsyncMock(wraps=db.execute)
        monkeypatch.setattr(db, "execute", read)
        labels = {key: Attention("unassigned", "", None, None, None) for key in cards}
        assert await _dependencies(db, cards, labels, set()) == set(cards)
        assert [k for k, att in labels.items() if att.dependency_blocked] == [("main", "root-0")]
        # One key lookup for `left` and `right`, then one walk behind them, however deep the chain.
        named, walk = (str(call.args[0]) for call in read.await_args_list)
        assert "RECURSIVE" not in named and "RECURSIVE" in walk
        assert "room_tasks.title" not in named + walk and "room_tasks.note" not in named + walk


async def test_closed_dependencies_off_the_page_need_no_recursive_statement(
    sqlite_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The board passes only unfinished cards, so a finished dependency is always off the page."""
    page = [card("waits", "finished", "dropped"), card("ready", "finished"), card("free")]
    cards = {(row.room, row.task_id): row for row in page}
    async with get_session() as db:
        db.add_all([*page, card("finished", "older", state="done"), card("older"),
                    card("dropped", state="cancelled")])
        await db.flush()
        read = AsyncMock(wraps=db.execute)
        monkeypatch.setattr(db, "execute", read)
        labels = {key: Attention("unassigned", "", None, None, None) for key in cards}
        assert await _dependencies(db, cards, labels, set()) == {("main", "waits")}
        assert labels["main", "waits"].label_ru == "Необходимая задача отменена"
        read.assert_awaited_once()
        assert "RECURSIVE" not in str(read.await_args.args[0])


async def test_a_page_without_dependencies_reads_nothing(sqlite_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    page = [card("free"), card("other"), card("inside", "free")]
    cards = {(row.room, row.task_id): row for row in page}
    async with get_session() as db:
        db.add_all(page)
        await db.flush()
        read = AsyncMock(wraps=db.execute)
        monkeypatch.setattr(db, "execute", read)
        labels = {key: Attention("unassigned", "", None, None, None) for key in cards}
        assert await _dependencies(db, cards, labels, set()) == {("main", "inside")}
        read.assert_not_awaited()


async def test_no_cross_room_pairs_or_edges_beyond_terminal_tasks(sqlite_db: Any) -> None:
    page = [card("a", "first", "completed"), card("b", "second", room="other")]
    cards = {(row.room, row.task_id): row for row in page}
    async with get_session() as db:
        db.add_all([*page, card("first", "cancelled"), card("second", "b", room="other"),
                    card("second"), card("first", room="other"),
                    card("completed", "archive", state="done"), card("archive"),
                    card("cancelled", "ignored", state="cancelled"), card("ignored")])
        await db.flush()
        statuses, cycles = await dependency_facts(db, cards, cards)
        assert statuses == {
            ("main", "a"): "open", ("main", "first"): "open", ("main", "completed"): "done",
            ("main", "cancelled"): "cancelled", ("other", "b"): "open", ("other", "second"): "open",
        }
        assert cycles == {("other", "b"), ("other", "second")}


async def test_terminal_cards_with_dependencies_do_not_read_database(
    sqlite_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = [card("done", "absent", state="done"), card("cancelled", "absent", state="cancelled")]
    cards = {(row.room, row.task_id): row for row in page}
    async with get_session() as db:
        read = AsyncMock(wraps=db.execute)
        monkeypatch.setattr(db, "execute", read)
        labels = {key: Attention("unassigned", "", None, None, None) for key in cards}
        assert await _dependencies(db, cards, labels, set(cards)) == set()
        read.assert_not_awaited()


async def test_public_legacy_node_can_return_to_a_visible_card_outside_the_roots(sqlite_db: Any) -> None:
    root = card("root", "legacy")
    legacy = card("legacy", "middle")
    middle = card("middle", "root", state="in_progress")
    page = {("main", row.task_id): row for row in [root, middle]}
    async with get_session() as db:
        db.add_all([root, legacy, middle])
        await db.flush()
        legacy.project = "work"
        legacy.personal = None
        await db.flush()
        with reading_as(False):
            statuses, cycles = await dependency_facts(db, page, [("main", "root")])
            assert set(statuses) == cycles == {("main", "root"), ("main", "legacy"), ("main", "middle")}


@pytest.mark.parametrize("on_page", [False, True])
@pytest.mark.parametrize("cycle", [False, True])
@pytest.mark.parametrize("project", ["personal", "ЛИЧНОЕ", "\tpersonal\t", " СеМьЯ\u00a0"])
async def test_personal_dependency_is_indistinguishable_from_missing(
    sqlite_db: Any, on_page: bool, cycle: bool, project: str
) -> None:
    root = card("root", "bridge" if cycle else "private")
    bridge = card("bridge", "private")
    private = card("private", "tail", state="open" if cycle else "cancelled")
    private.personal = True
    tail = card("tail", "root")
    page = [root, bridge, private, tail] if on_page else [root]
    cards = {(row.room, row.task_id): row for row in page}
    key = ("main", "root")
    async with get_session() as db:
        db.add_all([root, bridge, private, tail])
        await db.flush()
        with reading_as(False):
            restricted = (await attention_map(db, page, utc_naive_now(), for_display=True))[key]
            assert restricted.label_ru == ("Ждёт завершения других задач · 1" if cycle else
                                           "Не найдена необходимая задача")
            statuses, cycles = await dependency_facts(db, cards, [key])
            assert set(statuses) == ({key, ("main", "bridge")} if cycle else {key})
            assert not cycles
        with reading_as(True):
            allowed = (await attention_map(db, page, utc_naive_now(), for_display=True))[key]
            assert allowed.label_ru == ("Циклическая зависимость задач" if cycle else
                                        "Необходимая задача отменена")
        # Legacy cards use the project until an explicit mark is recorded.
        private.project = project
        private.personal = None
        await db.flush()
        with reading_as(False):
            assert await dependency_facts(db, cards, [key]) == (statuses, cycles)
        with reading_as(True):
            assert (await attention_map(db, page, utc_naive_now(), for_display=True))[key].label_ru == allowed.label_ru
        with reading_as(False):
            private.project = "work"
            private.personal = None
            await db.flush()
            assert (await attention_map(db, page, utc_naive_now(), for_display=True))[key].label_ru == allowed.label_ru
            private.project = project
            private.personal = False
            await db.flush()
            public = (await attention_map(db, page, utc_naive_now(), for_display=True))[key]
            assert public.label_ru == allowed.label_ru
