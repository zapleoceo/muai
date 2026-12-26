"""Сценарии `find_entity_by_name` для SQLite (юнит) и Postgres (интеграция). Имена выдуманные.

Каждый сценарий сам заводит сущности в пустой базе и сам проверяет ответ: порядок выбора должен
совпадать на обеих базах.
"""
from __future__ import annotations

from vera_shared.db.engine import get_session
from vera_shared.db.models_graph import EntityAliasRow, EntityRow
from vera_shared.graph.merge import merge_entities
from vera_shared.graph.repo import find_entity_by_name
from vera_shared.graph.repo_entity_lookup import CANDIDATES_LIMIT


async def add(name: str, *aliases: str, kind: str = "person") -> int:
    async with get_session() as s:
        row = EntityRow(type=kind, name=name, attributes={})
        s.add(row)
        await s.flush()
        for n, alias in enumerate(aliases):
            s.add(EntityAliasRow(entity_id=row.id, source="test", display_name=alias,
                                 identifier=f"{row.id}:{n}"))
        return row.id


async def namesakes_are_listed_not_picked() -> None:
    first, second = await add("Зорин Тимофей"), await add("Зорин Тимофей")
    await add("Тимофеев Глеб")
    match = await find_entity_by_name("зорин тимофей")
    assert match.entity_id is None and match.ambiguous and not match.truncated
    assert list(match.candidates) == [{"id": first, "name": "Зорин Тимофей"},
                                      {"id": second, "name": "Зорин Тимофей"}]
    assert [c["id"] for c in (await find_entity_by_name("Зорин")).candidates] == [first, second]
    for _ in range(CANDIDATES_LIMIT + 1):
        await add("Лирин Ефим")
    crowd = await find_entity_by_name("Лирин Ефим")
    assert len(crowd.candidates) == CANDIDATES_LIMIT and crowd.truncated
    assert crowd.ambiguity()["candidates_truncated"] is True


async def exact_name_beats_word_and_part() -> None:
    exact = await add("Ника")
    await add("Вероника Тестова")
    await add("Ника Полозова")
    assert (await find_entity_by_name("  НИКА ")).entity_id == exact
    word = await add("Ян Сорокин")
    await add("Янина Ковальская")
    assert (await find_entity_by_name("ян")).entity_id == word
    part = await add("Ковальчук Остап")
    assert (await find_entity_by_name("Ковальч")).entity_id == part
    assert not (await find_entity_by_name("ника", type="group")).entity_id
    assert (await find_entity_by_name("Никого Такого")).entity_id is None
    assert not (await find_entity_by_name("   ")).ambiguous


async def exact_alias_ranks_after_exact_name() -> None:
    arseny = await add("Арсений Грачёв", "Сеня")
    await add("Сенягин Олег")
    assert (await find_entity_by_name(" сеня ")).entity_id == arseny
    miron = await add("Мирон")
    await add("Мирон Белов", "Мирон")
    assert (await find_entity_by_name("мирон")).entity_id == miron


async def percent_and_underscore_are_plain_characters() -> None:
    percent = await add("100% Тестовый")
    await add("1000 Тестовый")
    assert (await find_entity_by_name("100%")).entity_id == percent
    under = await add("lev_kot")
    await add("levxkot")
    assert (await find_entity_by_name("lev_kot")).entity_id == under
    assert (await find_entity_by_name("%")).entity_id == percent


async def cyrillic_case_does_not_matter() -> None:
    darya = await add("Ёлкина Дарья")
    assert (await find_entity_by_name("ЁЛКИНА ДАРЬЯ")).entity_id == darya
    assert (await find_entity_by_name("дарья")).entity_id == darya
    assert (await find_entity_by_name("ёлкИНА")).entity_id == darya


async def merged_record_is_not_returned() -> None:
    keep, drop = await add("Тихон Волков"), await add("Тихон Волков")
    assert (await find_entity_by_name("Тихон Волков")).ambiguous
    await merge_entities(keep, [drop], "тест: один человек")
    match = await find_entity_by_name("Тихон Волков")
    assert match.entity_id == keep and not match.ambiguous
    gone = await add("Тиша Волкова")
    await merge_entities(keep, [gone], "тест: прежнее имя")
    assert (await find_entity_by_name("Тиша")).entity_id is None


CASES = (
    namesakes_are_listed_not_picked,
    exact_name_beats_word_and_part,
    exact_alias_ranks_after_exact_name,
    percent_and_underscore_are_plain_characters,
    cyrillic_case_does_not_matter,
    merged_record_is_not_returned,
)
