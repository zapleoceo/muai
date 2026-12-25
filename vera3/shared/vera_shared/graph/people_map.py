"""Карта людей вокруг одного человека: кольцо — как часто и недавно общаются, круг — что у них общего.

Близость — расчёт по дням общения из `pair_stats`, а не факт отношений и не число упоминаний:
чужое имя в новости человека не приближает. Ничего не пишет.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from vera_shared.graph.connection_types import Connection
from vera_shared.graph.connections import connections_by_partner
from vera_shared.graph.pair_stats import PairStats, partner_stats
from vera_shared.graph.people_map_data import group_people, map_people, project_people
from vera_shared.timeutil import utc_naive_now

#: Слои личной сети по Данбару: место в списке и сколько дней общения нужно не меньше.
RINGS: tuple[tuple[int, float], ...] = ((5, 10.0), (15, 5.0), (50, 2.0), (150, 0.5))
OUTER_RING = len(RINGS)
#: Родные не дальше третьего кольца, даже если переписываетесь редко; место тогда не по общению (`lifted`).
FAMILY_RING = 2
#: День в общем чате — половина дня личного разговора; год молчания делит близость пополам.
SHARED_DAY = 0.5
HALF_LIFE_DAYS = 365.0
MAX_CIRCLES = 8
#: Столько близости должно набраться у ещё не распределённых людей группы.
MIN_CIRCLE = 3
FAMILY, COLLEAGUES, FRIENDS, OTHER = "Семья", "Коллеги", "Друзья", "Другие люди"
PROJECT_NAMES = {"itstep": "IT STEP", "veranda": "Veranda"}
_FAMILY_ROLES = frozenset({"spouse_of", "parent_of"})
_ROLE_CIRCLES = ((COLLEAGUES, frozenset({"coworker_of", "boss_of", "co_founder_of"})),
                 (FRIENDS, frozenset({"friend_of"})))


def closeness(stats: PairStats, now: datetime) -> float:
    """Дни общения с поправкой на личное и давность."""
    direct = min(stats.active_days, stats.dm_days + stats.mail_days)
    days = direct + SHARED_DAY * (stats.active_days - direct)
    age = max(0.0, (now - stats.last_at).total_seconds() / 86400) if stats.last_at else HALF_LIFE_DAYS
    return days * 0.5 ** (age / HALF_LIFE_DAYS)


def ring_of(place: int, score: float) -> int:
    """Кольцо человека на месте `place` (с нуля) в списке по близости."""
    for ring, (limit, floor) in enumerate(RINGS):
        if place < limit and score >= floor:
            return ring
    return OUTER_RING


def _roles(conn: Connection | None) -> set[str]:
    return {r.predicate for r in conn.roles} if conn else set()


def assign_circles(rings: Mapping[int, int], roles: Mapping[int, set[str]],
                   projects: Mapping[str, set[int]],
                   groups: Mapping[tuple[int, str], set[int]]) -> tuple[list[str], dict[int, int]]:
    """Названия кругов и номер круга у каждого человека; один человек — один круг.

    Порядок: семья, рабочие проекты, общие группы (сначала та, что объясняет больше близких),
    затем роль. Не попавшие никуда — последний круг «Другие люди»."""
    free, names = set(rings), []
    assign: dict[int, int] = {}

    def take(name: str, members: set[int]) -> None:
        if not members:
            return
        assign.update(dict.fromkeys(members, len(names)))
        names.append(name)
        free.difference_update(members)

    take(FAMILY, {i for i in free if roles.get(i, set()) & _FAMILY_ROLES})
    for project, members in sorted(projects.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        take(PROJECT_NAMES.get(project, project), members & free)
    by_role = [(name, wanted) for name, wanted in _ROLE_CIRCLES
               if any(r & wanted for r in roles.values())]

    def pull(item: tuple[tuple[int, str], set[int]]) -> tuple[int, int]:
        (group_id, _), members = item
        return sum(OUTER_RING - rings[i] for i in members & free), -group_id

    left = dict(groups)
    while left and len(names) < MAX_CIRCLES - len(by_role):
        key, members = max(left.items(), key=pull)
        del left[key]
        fresh = members & free
        if len(fresh) < MIN_CIRCLE or pull((key, members))[0] < MIN_CIRCLE:
            continue
        take(key[1], fresh)
    for name, wanted in by_role:
        take(name, {i for i in free if roles.get(i, set()) & wanted})
    take(OTHER, set(free))
    return names, assign


async def people_map(center_id: int, owner_id: int | None = None) -> dict[str, Any]:
    """Люди, с кем `center_id` общался или связан ролью; первыми те, с кем общение чаще и недавнее."""
    now = utc_naive_now()
    stats, conns = await asyncio.gather(partner_stats(center_id), connections_by_partner(center_id))
    ids = sorted({i for i, st in stats.items() if st.active_days > 0} | set(conns))
    people, projects, groups = await asyncio.gather(
        map_people(ids), project_people(ids, center_id, owner_id), group_people(ids, center_id))
    empty = PairStats()
    score = {i: closeness(stats.get(i, empty), now) for i in people}
    order = sorted(people, key=lambda i: (-score[i], i))
    roles = {i: _roles(conns.get(i)) for i in people}
    rings = {i: ring_of(place, score[i]) for place, i in enumerate(order)}
    lifted = {i for i in people if roles[i] & _FAMILY_ROLES and rings[i] > FAMILY_RING}
    rings.update(dict.fromkeys(lifted, FAMILY_RING))
    known = set(people)
    names, circle = assign_circles(rings, roles, {k: v & known for k, v in projects.items()},
                                   {k: v & known for k, v in groups.items()})
    rows = []
    for i in sorted(order, key=lambda i: rings[i]):
        st, conn = stats.get(i, empty), conns.get(i)
        rows.append({"id": i, "name": people[i].name, "username": people[i].username,
                     "ring": rings[i], "lifted": i in lifted, "circle": circle[i], "days": st.active_days,
                     "first_at": st.first_at.date().isoformat() if st.first_at else None,
                     "last_at": st.last_at.date().isoformat() if st.last_at else None,
                     "role": _role(conn, center_id)})
    return {"people": rows, "circles": [
        {"name": name, "count": sum(c == n for c in circle.values()), "other": name == OTHER}
        for n, name in enumerate(names)]}


def _role(conn: Connection | None, viewer_id: int) -> tuple[str, str] | None:
    if conn is None:
        return None
    main = conn.main
    if main.subject_id is None:
        return main.predicate, "both"
    return main.predicate, "out" if main.subject_id == viewer_id else "in"
