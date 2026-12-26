"""Тройки с одним адресом или ником: автослияние не должно принять их за пару.

Одни проверки идут на SQLite (`test_collision_parity.py`) и на Postgres (`test_collision_trios_pg.py`).
Имена и адреса вымышленные."""
from __future__ import annotations

from vera_shared.db.engine import get_session
from vera_shared.db.models_graph import EntityAliasRow, EntityRow
from vera_shared.graph import collisions, dedup
from vera_shared.graph.auto_merge import find_pairs
from vera_shared.graph.collision_groups import KELVIN, STRIPPED
from vera_shared.graph.dupe_snapshot import load_snapshot

NAME = "Kira Zorina"
#: третье написание отличается регистром: где `lower()` знает только латиницу, база вернёт двоих
NON_ASCII_TRIOS = [("жук", "жук", "ЖУК"), ("üna", "üna", "ÜNA"), ("i\u0307na", "i\u0307na", "\u0130NA")]


async def _trio(*spellings: str) -> None:
    """Трое с одним именем и номером Telegram: кроме размера группы слиянию ничто не мешает."""
    async with get_session() as s:
        for spelling in spellings:
            ent = EntityRow(type="person", name=NAME, attributes={
                "email": spelling, "username": spelling, "tg_id": "9500001"})
            s.add(ent)
            await s.flush()
            s.add(EntityAliasRow(entity_id=ent.id, source="telegram", confidence=1.0,
                                 identifier=f"handle:{ent.id}"))


async def _would_merge() -> tuple[list, list]:
    pairs = find_pairs(await load_snapshot(), await collisions.find_email_collisions(),
                       await dedup.find_alias_collisions(), set())
    return ([p for p in pairs if p.kind in ("email", "username")],
            await collisions.merge_email_collision_pairs(dry_run=True))


async def check_trios_stay_whole() -> None:
    """Каждый пробельный символ Python и знак кельвина: группа из трёх, слияний нет."""
    keys = [f"kira{n:02}@corp.example" for n in range(len(STRIPPED))]
    for key, space in zip(keys, STRIPPED, strict=True):
        await _trio(key, key, f"{space}{key}{space}")
    keys.append("kelvin@corp.example")
    await _trio(keys[-1], keys[-1], keys[-1].replace("k", KELVIN, 1))
    for groups, field in ((await collisions.find_email_collisions(), "email"),
                          (await dedup.find_alias_collisions(), "username")):
        assert sorted((g[field], g["size"]) for g in groups) == [(key, 3) for key in sorted(keys)]
    assert await _would_merge() == ([], [])


async def check_non_ascii_is_never_merged(spellings: tuple[str, str, str]) -> None:
    """Сколько из трёх нашла база, зависит от её локали; сливать нельзя в любом случае."""
    await _trio(*(f"{one}@corp.example" for one in spellings))
    for groups in (await collisions.find_email_collisions(), await dedup.find_alias_collisions()):
        assert [g["size"] in (2, 3) for g in groups] == [True]
    assert await _would_merge() == ([], [])
