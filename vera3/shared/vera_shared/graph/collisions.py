"""Детерминированные дубли по рабочему email — не догадка, а факт.

Рабочий email глобально уникален: две person-сущности, претендующие на один
адрес, — это один человек, попавший в граф дважды. Тот же класс, что коллизия
`@username` в telegram, и решается так
же: однозначные пары сливаются, неоднозначные группы остаются владельцу.

Откуда берутся. `upsert_entity` заводит НОВУЮ сущность, если своего алиаса ещё
нет, поэтому до появления `upsert_entity_linked` человек множился по записи на
канал. Замер 2026-08-26: Igor Burozya, Olga Smyachko, Ruslan Kolpiukh —
по две сущности (gmail + slack) с буквально одинаковым адресом
`*@itstep.org`; Yevhenii Vishnenko — три.

Претендовать на адрес можно двумя способами, и оба считаются:

* алиас `(gmail, <адрес>)` — так его держит почтовый ингестор;
* `attributes.email` — так его записывает профиль Slack.

`merge_email_collision_pairs` вызывает только ручной скрипт. Без владельца пары сливает
`auto_merge`: там кроме адреса должно совпасть имя.
"""
from __future__ import annotations

import logging

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.engine import get_session
from vera_shared.db.models_graph import (
    EntityAliasRow,
    EntityRow,
    MembershipRow,
    RelationshipRow,
)
from vera_shared.graph.collision_groups import (
    chunked,
    collect_groups,
    colliding_ids,
    complete_on_any_database,
    sql_normalized,
)
from vera_shared.graph.keeper import choose_keeper
from vera_shared.graph.merge_actions import apply_merge, settled_pairs
from vera_shared.graph.merge_errors import MergeError
from vera_shared.graph.merge_guard import MergeBlocked

log = logging.getLogger(__name__)

MAX_PER_PASS = 20
CLIENT = "merge-email"
# Вес сущности: сколько раз она стоит в этих столбцах (связь с собой считается дважды).
_WEIGHT_COLUMNS = (
    RelationshipRow.subject_entity_id,
    RelationshipRow.object_entity_id,
    MembershipRow.child_entity_id,
)


def normalize_email(value: str | None) -> str:
    return (value or "").strip().lower()


def _email_keys() -> Select:
    """По строке на человека: номер и адрес.

    Адрес — первый по id алиас gmail, а если его нет или он пуст — `attributes.email`.
    """
    first = (select(EntityAliasRow.entity_id, func.min(EntityAliasRow.id).label("alias_id"))
             .where(EntityAliasRow.source == "gmail")
             .group_by(EntityAliasRow.entity_id).subquery())
    gmail = aliased(EntityAliasRow)
    key = func.coalesce(func.nullif(sql_normalized(gmail.identifier), ""),
                        sql_normalized(EntityRow.attributes["email"].as_string()))
    return (select(EntityRow.id, key.label("match_key"))
            .select_from(EntityRow)
            .outerjoin(first, first.c.entity_id == EntityRow.id)
            .outerjoin(gmail, gmail.id == first.c.alias_id)
            .where(EntityRow.type == "person", key.like("%@%")))


async def _load_claimants(s: AsyncSession, ids: list[int]) -> tuple[list, dict, dict]:
    """Люди по номерам (по возрастанию), их алиасы `(source, identifier)` по id и вес."""
    people: list = []
    aliases: dict[int, list[tuple[str, str]]] = {}
    weight: dict[int, int] = {}
    for part in chunked(ids):
        people += (await s.execute(
            select(EntityRow.id, EntityRow.name, EntityRow.attributes)
            .where(EntityRow.id.in_(part)).order_by(EntityRow.id))).all()
        for entity_id, source, identifier in (await s.execute(
                select(EntityAliasRow.entity_id, EntityAliasRow.source, EntityAliasRow.identifier)
                .where(EntityAliasRow.entity_id.in_(part)).order_by(EntityAliasRow.id))).all():
            aliases.setdefault(entity_id, []).append((source, identifier))
        for column in _WEIGHT_COLUMNS:
            for entity_id, n in (await s.execute(
                    select(column, func.count()).where(column.in_(part)).group_by(column))).all():
                weight[entity_id] = weight.get(entity_id, 0) + n
    return people, aliases, weight


async def find_email_collisions(min_group: int = 2) -> list[dict]:
    """Группы person-сущностей, претендующих на один рабочий email.

    Сначала база находит совпавшие адреса (`colliding_ids`), затем читаются люди, алиасы и
    вес только из этих групп. Только ORM: тесты идут на SQLite, а `string_agg` и операторы
    JSON Postgres туда не переносятся. Первый заход на сырых SQL молча вернул пусто.
    """
    async with get_session() as s:
        people, aliases, weight = await _load_claimants(
            s, await colliding_ids(s, _email_keys(), min_group))

    def keyed():
        for entity_id, name, attributes in people:
            own = aliases.get(entity_id, [])
            gmail = next((ident for source, ident in own if source == "gmail"), None)
            attrs = attributes if isinstance(attributes, dict) else {}
            email = normalize_email(gmail) or normalize_email(attrs.get("email"))
            yield (email if "@" in email else ""), {
                "id": entity_id, "name": name,
                "weight": weight.get(entity_id, 0),
                "sources": sorted({source for source, _ in own}),
            }

    return collect_groups(keyed(), "email", min_group)


def pick_keeper(candidates: list[dict]) -> tuple[dict, dict]:
    """→ (кого оставляем, кого сливаем).

    Правило общее (`keeper.choose_keeper`): больше вес — переносить меньше строк, при
    равенстве — меньший id. Сливаемая — лучшая из оставшихся.
    """
    keeper = choose_keeper(candidates, _weight, _ident)
    merged = choose_keeper([c for c in candidates if c is not keeper], _weight, _ident)
    return keeper, merged


def _weight(candidate: dict) -> int:
    return candidate["weight"]


def _ident(candidate: dict) -> int:
    return candidate["id"]


async def merge_email_collision_pairs(dry_run: bool = True) -> list[dict]:
    """Слить однозначные пары: ровно ДВЕ person-сущности на один email.

    Группы из трёх и более не трогаем — там уже не «пара», и разбирать их
    должен владелец глазами. Адрес не из ASCII тоже остаётся владельцу: группа могла прийти
    неполной (`complete_on_any_database`). По умолчанию только считает; за проход сливает не больше
    `MAX_PER_PASS` пар через `apply_merge` (журнал, откат `undo`). `blocked` в решении:
    слияние отклонено защитой.
    """
    done: list[dict] = []
    settled = await settled_pairs()
    for group in await find_email_collisions(min_group=2):
        if group["size"] != 2:
            log.warning("email: %d сущностей на один адрес, не пара", group["size"])
            continue
        if not complete_on_any_database(group["email"]):
            log.warning("email: адрес пары не из ASCII, слияние только вручную")
            continue
        keeper, merged = pick_keeper(group["candidates"])
        if tuple(sorted((keeper["id"], merged["id"]))) in settled:
            continue
        if not dry_run and len(done) >= MAX_PER_PASS:
            break
        decision = {
            "email": group["email"],
            "keeper": keeper["id"], "keeper_name": keeper["name"],
            "keeper_sources": keeper["sources"],
            "merged": merged["id"], "merged_name": merged["name"],
            "merged_sources": merged["sources"],
        }
        if not dry_run:
            try:
                result = await apply_merge(keeper["id"], [merged["id"]], "один рабочий email", CLIENT)
            except (MergeBlocked, MergeError) as error:
                decision["blocked"] = str(error)
            else:
                decision["moved"] = result["counts"]
                decision["audit_id"] = result["audit_id"]
                log.info("сущность #%s слита в #%s, журнал %s", merged["id"], keeper["id"],
                         result["audit_id"])
        done.append(decision)
    return done
