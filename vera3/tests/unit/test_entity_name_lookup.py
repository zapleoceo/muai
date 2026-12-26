"""Поиск сущности по имени на SQLite: постоянный порядок, тёзки списком. Сценарии — `name_lookup_kit`."""
from __future__ import annotations

import pytest
from console_kit import client, console_app
from dashboard.console.vera.gate import PREFIX
from name_lookup_kit import CASES, add
from vera_mcp import read_tools
from vera_shared.graph.repo_entity_lookup import NameMatch

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.__name__)
async def test_find_entity_by_name(sqlite_db, case):
    await case()


async def test_mcp_entity_context_lists_namesakes_and_keeps_single_match(sqlite_db):
    first, second = await add("Кедров Ипат"), await add("Кедров Ипат")
    reply = await read_tools.entity_context(name="Кедров Ипат")
    assert reply["ambiguous"] is True and "connections" not in reply
    assert [c["id"] for c in reply["candidates"]] == [first, second]
    single = await add("Ульяна Пестова")
    assert (await read_tools.entity_context(name="ульяна"))["entity_id"] == single


async def test_pult_graph_search_gives_candidates_instead_of_a_random_focus(sqlite_db):
    first, second = await add("Кедров Ипат"), await add("Кедров Ипат")
    async with client(console_app()) as owner:
        graph = (await owner.get(f"{PREFIX}/people/graph", params={"q": "кедров"})).json()
        assert graph["focus_id"] is None and graph["ambiguous"] is True
        assert [c["id"] for c in graph["candidates"]] == [first, second]
        single = await add("Ульяна Пестова")
        focused = (await owner.get(f"{PREFIX}/people/graph", params={"q": "Пестова"})).json()
        assert focused["focus_id"] == single and "candidates" not in focused


async def test_single_match_has_no_candidates():
    assert not NameMatch(entity_id=5).ambiguous
    assert NameMatch(candidates=({"id": 1, "name": "А"}, {"id": 2, "name": "А"})).ambiguous
