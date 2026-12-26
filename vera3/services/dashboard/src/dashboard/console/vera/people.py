"""«Люди»: граф связей, карточка человека и поиск; чтение тех же данных, что `/graph`."""
from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import HTTPException, Path, Query, Response
from vera_shared.graph.avatars import available_avatar_ids, get_avatar
from vera_shared.graph.clusters import get_clusters
from vera_shared.graph.connections import CONNECTIONS_LIMIT
from vera_shared.graph.dedup import get_entity_context
from vera_shared.graph.manual_roles import MANUAL_ROLES
from vera_shared.graph.merge_candidates import entity_summaries
from vera_shared.graph.panel import entity_aliases, entity_panel
from vera_shared.graph.panel_events import recent_events_status
from vera_shared.graph.people_map import people_map
from vera_shared.graph.rel_canon import INVERSE
from vera_shared.graph.rel_extract import PREDICATES
from vera_shared.graph.repo import (
    find_entity_by_alias,
    find_entity_by_name,
    get_entity,
    graph_snapshot,
)
from vera_shared.graph.search import search_entities
from vera_shared.redact_view import redact_tree

from dashboard.auth import OWNER_ID
from dashboard.console.vera.gate import section_router
from dashboard.graph_labels import predicate_label, role_label
from dashboard.manual_roles_ui import ROLE_TEXT
from dashboard.render import initials_avatar_svg

router = section_router()
EntityId = Annotated[int, Query(ge=1, le=2**63 - 1)]
PersonId = Annotated[int, Path(ge=1, le=2**63 - 1)]
SEARCH_SHOWN = 8
MIN_QUERY = 2
# `reports_to` и `child_of` хранятся как `boss_of` и `parent_of`: в фильтре их не предлагаем
_PREDICATES = ["member_of", *(p for p in PREDICATES if p not in INVERSE)]


async def _owner_fields() -> dict[str, object]:
    owner_id = await find_entity_by_alias("telegram", f"user:{OWNER_ID}")
    owner = await get_entity(owner_id) if owner_id else None
    return {"owner_id": owner.id if owner else None, "owner_name": owner.name if owner else None}


@router.get("/people/graph")
async def vera_graph(min_degree: Annotated[int, Query(ge=1, le=50)] = 2,
                     limit: Annotated[int, Query(ge=1, le=800)] = 300,
                     predicate: Annotated[str | None, Query(max_length=80)] = None,
                     focus: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
                     q: Annotated[str | None, Query(max_length=80)] = None) -> dict[str, Any]:
    focus_id = focus
    ambiguity: dict[str, Any] = {}
    if focus_id is None and q and q.strip():
        match = await find_entity_by_name(q.strip())
        focus_id = match.entity_id
        if match.ambiguous:   # тёзки: фокуса нет, кандидаты — чтобы уточнить через `focus`
            ambiguity = match.ambiguity()
    snap = await graph_snapshot(min_degree=min_degree, limit=limit,
                                predicate=predicate or None, focus_id=focus_id)
    snap["focus_id"] = focus_id
    snap.update(ambiguity)
    nodes = snap["nodes"]
    clusters, avatar_ids = await asyncio.gather(get_clusters(), available_avatar_ids([n["id"] for n in nodes]))
    for node in nodes:
        node["has_avatar"] = node["id"] in avatar_ids
    if clusters:
        assign = clusters.get("assign", {})
        for node in nodes:
            node["cluster"] = assign.get(str(node["id"]))
        snap["cluster_labels"] = clusters.get("labels", {})
        snap["clusters_at"] = clusters.get("computed_at")
    snap["predicates"] = [{"key": key, "label": predicate_label(key)} for key in _PREDICATES]
    return redact_tree(snap)


@router.get("/people/map")
async def vera_people_map(center: EntityId | None = None) -> dict[str, Any]:
    """Карта людей вокруг `center`; без него — вокруг владельца."""
    owner = await _owner_fields()
    center_id = center or owner["owner_id"]
    person = await get_entity(int(center_id)) if center_id else None
    if person is None:
        if center:
            raise HTTPException(404, "Человек не найден")
        return {"center": None, "owner_id": None, "people": [], "circles": []}
    data = await people_map(person.id, owner["owner_id"])
    photos = await available_avatar_ids([person.id, *(p["id"] for p in data["people"])])
    for row in data["people"]:
        row["has_avatar"] = row["id"] in photos
        row["role"] = role_label(*row["role"]) if row["role"] else None
    return redact_tree({**data, "owner_id": owner["owner_id"], "center": {
        "id": person.id, "name": person.name, "has_avatar": person.id in photos}})


@router.get("/people/roles")
async def vera_roles() -> dict[str, Any]:
    """Роли для «Указать связь»: ключ хранится, подпись показывается."""
    return {"roles": [{"key": key, "text": ROLE_TEXT[key]} for key in MANUAL_ROLES]}


@router.get("/people/search")
async def vera_people_search(q: Annotated[str, Query(max_length=80)] = "",
                             exclude: EntityId | None = None) -> dict[str, Any]:
    if len(q.strip()) < MIN_QUERY:
        return {"people": []}
    found = [p for p in await search_entities(q.strip(), limit=SEARCH_SHOWN + 1)
             if p["id"] != exclude][:SEARCH_SHOWN]
    summaries = await entity_summaries([p["id"] for p in found])
    return redact_tree({"people": [summaries[p["id"]] for p in found if p["id"] in summaries]})


@router.get("/people/{entity_id}")
async def vera_person(entity_id: PersonId, all: bool = False) -> dict[str, Any]:
    options: dict[str, object] = {"with_events": False}
    if all:
        options["connections_limit"] = CONNECTIONS_LIMIT
    panel = await entity_panel(entity_id, raw=False, **options)
    if panel is None:
        raise HTTPException(404, "Человек не найден")
    panel.update(await _owner_fields())
    for conn in panel["connections"]:
        for role in (conn["main"], *conn["also"]):
            role["label"] = role_label(role["predicate"], role["direction"])
    return redact_tree(panel)


@router.get("/people/{entity_id}/events")
async def vera_person_events(entity_id: PersonId) -> dict[str, Any]:
    events, partial = await recent_events_status(await entity_aliases(entity_id))
    return redact_tree({"events": events, "partial": partial})


@router.get("/people/{entity_id}/avatar")
async def vera_avatar(entity_id: PersonId) -> Response:
    got = await get_avatar(entity_id)
    if got is not None:
        image, mime = got
        return Response(content=image, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})
    name = (await get_entity_context(entity_id)).get("name")
    return Response(content=initials_avatar_svg(name, seed=entity_id), media_type="image/svg+xml",
                    headers={"Cache-Control": "private, max-age=3600"})
