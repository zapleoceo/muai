"""SQL чтения для дедупа сущностей: имена, @username, досье, контекст ревью."""
from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from sqlalchemy import Select, bindparam, exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_graph import EntityAliasRow, EntityRow
from vera_shared.events.visibility import NOT_HIDDEN_SQL
from vera_shared.graph.collision_groups import chunked, colliding_ids, sql_normalized


def _as_dict(attrs: Any) -> dict:
    """attributes column → dict. JSONB (Postgres prod) comes back as dict;
    JSON via raw text() on SQLite (tests) comes back as a str — parse it."""
    if isinstance(attrs, str):
        try:
            return json.loads(attrs) or {}
        except ValueError:
            return {}
    return attrs or {}


async def load_entity_names() -> list[tuple[int, str]]:
    async with get_session() as s:
        rows = (await s.execute(text(
            "SELECT id, name FROM entities WHERE name IS NOT NULL"
        ))).all()
    return [tuple(row) for row in rows]


def _handle_keys() -> Select:
    """Только сущности Telegram: в другой сети тот же ник бывает у другого человека."""
    telegram = exists().where(EntityAliasRow.entity_id == EntityRow.id,
                              EntityAliasRow.source == "telegram")
    key = sql_normalized(EntityRow.attributes["username"].as_string())
    return select(EntityRow.id, key.label("match_key")).where(telegram, key != "")


async def load_handle_candidates(
    session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] = get_session,
    min_group: int = 2,
) -> list[dict]:
    """Сущности Telegram, чей @username совпал хотя бы у `min_group` из них, по возрастанию id.

    Группы находит база (`colliding_ids`), строки читаются только для них.
    """
    async with session_factory() as s:
        rows: list[dict] = []
        for part in chunked(await colliding_ids(s, _handle_keys(), min_group)):
            rows += [dict(r) for r in (await s.execute(
                select(EntityRow.id, EntityRow.name, EntityRow.type, EntityRow.attributes)
                .where(EntityRow.id.in_(part)).order_by(EntityRow.id)
            )).mappings().all()]
    return rows


async def load_dossier_entities(s: AsyncSession, entity_ids: list[int]) -> list[Any]:
    return list((await s.execute(
        text("SELECT id, name, type, attributes FROM entities WHERE id IN :ids")
        .bindparams(bindparam("ids", expanding=True)),
        {"ids": entity_ids},
    )).mappings().all())


async def load_sender_samples(s: AsyncSession, tgids: list[str]) -> list[Any]:
    return list((await s.execute(text(f"""
        SELECT sender_id, content_text FROM (
          SELECT metadata->>'sender_id' AS sender_id, content_text,
                 row_number() OVER (PARTITION BY metadata->>'sender_id'
                                    ORDER BY occurred_at DESC) AS rn
          FROM events
          WHERE source='telegram' AND metadata->>'sender_id' IN :t
            AND {NOT_HIDDEN_SQL}
        ) x WHERE rn <= 3
    """).bindparams(bindparam("t", expanding=True)), {"t": tgids})).all())


async def load_sender_chats(s: AsyncSession, tgids: list[str]) -> list[Any]:
    return list((await s.execute(text(f"""
        SELECT metadata->>'sender_id' AS sender_id,
               metadata->>'chat_title' AS chat_title, count(*) AS n
        FROM events
        WHERE source='telegram' AND metadata->>'sender_id' IN :t
          AND {NOT_HIDDEN_SQL}
        GROUP BY sender_id, chat_title
    """).bindparams(bindparam("t", expanding=True)), {"t": tgids})).all())


async def load_sender_projects(s: AsyncSession, tgids: list[str]) -> list[Any]:
    return list((await s.execute(text(f"""
        SELECT metadata->>'sender_id' AS sender_id, project, count(*) AS n
        FROM events
        WHERE source='telegram' AND metadata->>'sender_id' IN :t
          AND project IS NOT NULL AND {NOT_HIDDEN_SQL}
        GROUP BY sender_id, project
    """).bindparams(bindparam("t", expanding=True)), {"t": tgids})).all())


async def load_review_context(entity_id: int) -> tuple[Any, list[Any], list[Any]]:
    """Сущность, её алиасы и членства — одной сессией."""
    async with get_session() as s:
        ent = (await s.execute(text(
            "SELECT name, type, attributes FROM entities WHERE id = :eid"
        ), {"eid": entity_id})).mappings().first()

        aliases = list((await s.execute(text(
            "SELECT source, identifier, display_name FROM entity_aliases "
            "WHERE entity_id = :eid"
        ), {"eid": entity_id})).mappings().all())

        memberships = list((await s.execute(text(
            "SELECT parent_entity_id, role, first_seen_at FROM memberships "
            "WHERE child_entity_id = :eid LIMIT 50"
        ), {"eid": entity_id})).mappings().all())
    return ent, aliases, memberships
