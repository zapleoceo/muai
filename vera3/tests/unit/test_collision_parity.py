"""Сверка: поиск дублей по email и @username через группировку в базе даёт то же, что прежний.

До 2026-12-26 оба поиска читали в память весь граф: всех людей, все алиасы, связи и членства.
Ниже прежние реализации (`_old_*`), дословно, кроме порядка: у прежних запросов не было `ORDER BY`,
и порядок равных групп выбирала база, поэтому здесь он добавлен. Новые сравниваются с ними на одних данных:
группы, порядок групп и кандидатов, вес и каналы. Имена и адреса вымышленные.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlalchemy import select, text
from vera_shared.db.models_graph import (
    EntityAliasRow,
    EntityRow,
    MembershipRow,
    RelationshipRow,
)
from vera_shared.graph import collisions, dedup
from vera_shared.graph.collision_groups import KELVIN, STRIPPED, chunked, colliding_ids
from vera_shared.graph.dedup_store import _as_dict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collision_trios import (  # noqa: E402
    NON_ASCII_TRIOS,
    check_non_ascii_is_never_merged,
    check_trios_stay_whole,
)


async def _old_find_email_collisions(min_group: int = 2) -> list[dict]:
    from vera_shared.db.engine import get_session
    async with get_session() as s:
        people = (await s.execute(
            select(EntityRow).where(EntityRow.type == "person").order_by(EntityRow.id)
        )).scalars().all()
        aliases = (await s.execute(
            select(EntityAliasRow).order_by(EntityAliasRow.id))).scalars().all()
        rel_rows = (await s.execute(select(
            RelationshipRow.subject_entity_id, RelationshipRow.object_entity_id
        ))).all()
        mem_rows = (await s.execute(
            select(MembershipRow.child_entity_id))).scalars().all()

    by_entity: dict[int, list[EntityAliasRow]] = {}
    for a in aliases:
        by_entity.setdefault(a.entity_id, []).append(a)

    weight: dict[int, int] = {}
    for subject, obj in rel_rows:
        for side in (subject, obj):
            weight[side] = weight.get(side, 0) + 1
    for child in mem_rows:
        weight[child] = weight.get(child, 0) + 1

    groups: dict[str, list[dict]] = {}
    for person in people:
        own = by_entity.get(person.id, [])
        gmail = next((a.identifier for a in own if a.source == "gmail"), None)
        attrs = person.attributes if isinstance(person.attributes, dict) else {}
        email = collisions.normalize_email(gmail) or collisions.normalize_email(
            attrs.get("email"))
        if "@" not in email:
            continue
        groups.setdefault(email, []).append({
            "id": person.id, "name": person.name,
            "weight": weight.get(person.id, 0),
            "sources": sorted({a.source for a in own}),
        })

    out = [{"email": email, "candidates": members, "size": len(members)}
           for email, members in groups.items() if len(members) >= min_group]
    out.sort(key=lambda g: -g["size"])
    return out


async def _old_find_alias_collisions(min_group: int = 2) -> list[dict]:
    from vera_shared.db.engine import get_session
    async with get_session() as s:
        rows = [dict(r) for r in (await s.execute(text(
            "SELECT id, name, type, attributes FROM entities e WHERE EXISTS (SELECT 1 "
            "FROM entity_aliases a WHERE a.entity_id = e.id AND a.source = 'telegram') ORDER BY id"
        ))).mappings().all()]
    groups: dict[str, list[dict]] = {}
    for r in rows:
        attrs = _as_dict(r["attributes"])
        uname = (attrs.get("username") or "").strip().lower()
        if not uname:
            continue
        groups.setdefault(uname, []).append(
            {"id": r["id"], "name": r["name"], "type": r["type"]}
        )
    out = [
        {"username": uname, "candidates": members, "size": len(members)}
        for uname, members in groups.items()
        if len(members) >= min_group
    ]
    out.sort(key=lambda g: -g["size"])
    return out


async def _entity(name: str, *, attrs: dict | None = None, type_: str = "person",
                  aliases: list[tuple[str, str]] | None = None) -> int:
    from vera_shared.db.engine import get_session
    async with get_session() as s:
        ent = EntityRow(type=type_, name=name, attributes=attrs or {})
        s.add(ent)
        await s.flush()
        for source, identifier in aliases or []:
            s.add(EntityAliasRow(entity_id=ent.id, source=source,
                                 identifier=identifier, confidence=1.0))
            await s.flush()
        return ent.id


async def _link(subject: int, obj: int, predicate: str = "coworker_of") -> None:
    from vera_shared.db.engine import get_session
    async with get_session() as s:
        s.add(RelationshipRow(subject_entity_id=subject, object_entity_id=obj,
                              predicate=predicate))


async def _member(parent: int, child: int) -> None:
    from vera_shared.db.engine import get_session
    async with get_session() as s:
        s.add(MembershipRow(parent_entity_id=parent, child_entity_id=child,
                            source="telegram"))


async def _seed_emails() -> dict[str, int]:
    ids: dict[str, int] = {}
    # Пара только по профилю идёт раньше тройки: порядок групп — по размеру, затем по id.
    ids["bo1"] = await _entity("Borislava Tern", attrs={"email": "b.tern@acme.example"})
    ids["bo2"] = await _entity("Borislava Tern", attrs={"email": "B.Tern@ACME.example"})
    # Тройка: алиас gmail, разный регистр и пробелы, адрес только в профиле.
    ids["an1"] = await _entity("Anfisa Kolyvan",
                               aliases=[("gmail", "a.kolyvan@acme.example"),
                                        ("telegram", "user:9000001")])
    ids["an2"] = await _entity("Anfisa K", attrs={"email": "  A.Kolyvan@Acme.Example "},
                               aliases=[("slack", "user:UA1")])
    ids["an3"] = await _entity("A. Kolyvan", attrs={"email": "a.kolyvan@acme.example"})
    # Табуляция и перевод строки по краям — тоже пробелы.
    ids["ve1"] = await _entity("Vesna Orlik", attrs={"email": "v.orlik@acme.example\n"})
    ids["ve2"] = await _entity("Vesna Orlik", aliases=[("gmail", "\tV.ORLIK@acme.example")])
    # Алиас gmail важнее профиля: у gl1 адрес — алиас, профиль не считается.
    ids["gl1"] = await _entity("Gleb Zarnitsa", attrs={"email": "z.other@acme.example"},
                               aliases=[("gmail", "g.zarnitsa@acme.example")])
    ids["gl2"] = await _entity("Gleb Z", attrs={"email": "g.zarnitsa@acme.example"})
    ids["lone"] = await _entity("Lone Profile", attrs={"email": "z.other@acme.example"})
    # Два алиаса gmail: считается первый.
    ids["dv1"] = await _entity("Dvora Pell", aliases=[("gmail", "d.pell@acme.example"),
                                                      ("gmail", "d.pell2@acme.example")])
    ids["dv2"] = await _entity("Dvora Pell", attrs={"email": "d.pell2@acme.example"})
    ids["dv3"] = await _entity("D Pell", attrs={"email": "D.Pell@acme.example"})
    # Пустой алиас gmail уступает профилю.
    ids["em1"] = await _entity("Emil Sover", attrs={"email": "e.sover@acme.example"},
                               aliases=[("gmail", "   ")])
    ids["em2"] = await _entity("Emil Sover", attrs={"email": "e.sover@acme.example"})
    # Пустые адреса, мусор и не люди групп не дают.
    for n, email in enumerate(("", "   ", "", "не адрес", "не адрес")):
        ids[f"empty{n}"] = await _entity(f"Empty {n}", attrs={"email": email})
    ids["noattr"] = await _entity("No Attr")
    for n in range(2):
        ids[f"org{n}"] = await _entity(f"Org {n}", type_="organization",
                                       attrs={"email": "noreply@acme.example"})
    # Вес: связи (в обе стороны, связь с собой — дважды) и членства.
    chat = await _entity("Team Chat", type_="group")
    await _link(ids["an2"], ids["an3"])
    await _link(ids["an3"], ids["bo1"])
    await _link(ids["an3"], ids["an3"], "friend_of")
    await _link(ids["noattr"], ids["an2"], "friend_of")
    await _member(chat, ids["an1"])
    await _member(chat, ids["ve2"])
    return ids


async def _seed_handles() -> None:
    await _entity("News", type_="channel", attrs={"username": "newschan"},
                  aliases=[("telegram", "chat:-1001")])
    await _entity("News", attrs={"username": " NewsChan "},
                  aliases=[("telegram", "user:9100001")])
    # Тот же ник вне Telegram не считается.
    await _entity("News Slack", attrs={"username": "newschan"},
                  aliases=[("slack", "user:UN1")])
    for n in range(3):
        await _entity(f"Trio {n}", attrs={"username": "Trio_Fox" if n else "trio_fox"},
                      aliases=[("telegram", f"user:92000{n}")])
    for n, attrs in enumerate(({"username": ""}, {"username": "   "}, {}, {"username": ""})):
        await _entity(f"Blank {n}", attrs=attrs, aliases=[("telegram", f"user:93000{n}")])
    await _entity("Solo", attrs={"username": "solo_one"},
                  aliases=[("telegram", "user:9400001")])


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
@pytest.mark.parametrize("min_group", [1, 2, 3])
async def test_email_search_matches_the_old_one(min_group):
    await _seed_emails()
    old = await _old_find_email_collisions(min_group)
    assert old, "данные должны давать группы"
    assert await collisions.find_email_collisions(min_group) == old


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
async def test_email_groups_are_the_expected_ones():
    ids = await _seed_emails()
    groups = await collisions.find_email_collisions()
    assert [(g["email"], [c["id"] for c in g["candidates"]]) for g in groups] == [
        ("a.kolyvan@acme.example", [ids["an1"], ids["an2"], ids["an3"]]),
        ("b.tern@acme.example", [ids["bo1"], ids["bo2"]]),
        ("v.orlik@acme.example", [ids["ve1"], ids["ve2"]]),
        ("g.zarnitsa@acme.example", [ids["gl1"], ids["gl2"]]),
        ("d.pell@acme.example", [ids["dv1"], ids["dv3"]]),
        ("e.sover@acme.example", [ids["em1"], ids["em2"]]),
    ]
    trio = groups[0]["candidates"]
    assert [c["weight"] for c in trio] == [1, 2, 4]
    assert [c["sources"] for c in trio] == [["gmail", "telegram"], ["slack"], []]


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
@pytest.mark.parametrize("min_group", [1, 2, 3])
async def test_username_search_matches_the_old_one(min_group):
    await _seed_handles()
    old = await _old_find_alias_collisions(min_group)
    assert old
    assert await dedup.find_alias_collisions(min_group) == old


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
async def test_username_groups_are_the_expected_ones():
    await _seed_handles()
    groups = await dedup.find_alias_collisions()
    assert [(g["username"], g["size"]) for g in groups] == [("trio_fox", 3), ("newschan", 2)]


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
async def test_database_returns_only_members_of_groups():
    """Шаг в базе отдаёт номера только из групп: остальной граф в память не читается."""
    from vera_shared.db.engine import get_session
    ids = await _seed_emails()
    for n in range(30):
        await _entity(f"Single {n}", attrs={"email": f"single{n}@acme.example"})
    async with get_session() as s:
        found = await colliding_ids(s, collisions._email_keys(), 2)
    groups = await collisions.find_email_collisions()
    members = sorted(c["id"] for g in groups for c in g["candidates"])
    assert found == members
    # Одиночки и адрес второго алиаса gmail (dv2) в отбор базы не попадают.
    assert ids["lone"] not in found
    assert ids["dv2"] not in found


def test_chunked_splits_without_losing_ids():
    assert list(chunked([1, 2, 3, 4, 5], size=2)) == [[1, 2], [3, 4], [5]]
    assert list(chunked([])) == []


def test_stripped_and_kelvin_match_python():
    every = [chr(n) for n in range(sys.maxunicode + 1)]
    assert sorted(STRIPPED) == [ch for ch in every if not ch.strip()]
    assert [ch for ch in every if not ch.isascii() and ch.lower().isascii()] == [KELVIN]


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
async def test_a_trio_never_looks_like_a_pair():
    await check_trios_stay_whole()


@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.asyncio
@pytest.mark.parametrize("spellings", NON_ASCII_TRIOS)
async def test_non_ascii_keys_are_never_merged_without_a_person(spellings):
    await check_non_ascii_is_never_merged(spellings)
