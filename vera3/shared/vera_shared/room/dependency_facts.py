"""Dependencies for display. Load only edges reachable from this page, within each room.

Cards of the page cost no query. Their dependencies off the page are read by key; the recursive
statement runs only behind an unfinished card off the page that has dependencies of its own."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from sqlalchemy import Select, and_, case, column, func, select, true, tuple_, values
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.owner_block import Key, key_parts, of_keys
from vera_shared.room.privacy import may_name

_TERMINAL = ("done", "cancelled")


def _fields() -> tuple[Any, ...]:
    """Terminal cards keep no edges; a legacy card carries its project for `may_name`."""
    t = RoomTaskRow
    edges = case((t.status.not_in(_TERMINAL), t.depends_on)).label("edges")
    legacy_project = case((t.personal.is_(None), t.project)).label("project")
    return (t.room, t.task_id, t.status, edges, t.personal, legacy_project)


def _named(part: list[Key]) -> Select:
    """The first hop off the page is a plain key lookup: it is nearly always a closed card,
    and the recursive statement cost about a second per board read (30.12.2026)."""
    return select(*_fields()).where(of_keys(RoomTaskRow.room, RoomTaskRow.task_id, part))


def _reachable(part: list[Key], *, sqlite: bool) -> Select:
    """UNION deduplicates vertices, even across cycles and converging branches.

    The statement checks no privacy: `may_name` filters its rows, and only cards marked
    public are expanded here. The rest return to the caller, which resumes behind them."""
    t = RoomTaskRow
    fields = _fields()
    if sqlite:
        initial = select(*fields).where(tuple_(t.room, t.task_id).in_(part))
    else:
        roots = values(column("room", t.room.type), column("task_id", t.task_id.type),
                       name="roots").data(part)
        seed = (select(*fields).where(t.room == roots.c.room, t.task_id == roots.c.task_id)
                .correlate(roots).limit(1).lateral())
        initial = select(seed).select_from(roots.join(seed, true()))
    nodes = initial.cte("nodes", recursive=True)
    if sqlite:
        child = func.json_each(nodes.c.edges).table_valued("value")
    else:
        child = func.jsonb_array_elements_text(nodes.c.edges).table_valued("value").render_derived()
    source = nodes.join(child, nodes.c.personal.is_(False))
    match = and_(t.room == nodes.c.room, t.task_id == child.c.value)
    if sqlite:
        # Keep json_each before the key lookup. An inner join can scan the room per node.
        following = select(*fields).select_from(source.outerjoin(t, match))
    else:
        # jsonb_array_elements_text estimates 100 rows per edge list. Limit by the unique key
        # inside LATERAL so a large estimate cannot turn this into a hash of the archive.
        target = select(*fields).where(match).correlate(nodes, child).limit(1).lateral()
        following = select(target).select_from(source.join(target, true()))
    reached = nodes.union(following)
    return select(reached).where(reached.c.task_id.is_not(None))


def _cycles(graph: dict[Key, set[Key]]) -> set[Key]:
    """Iterative Kosaraju. A task waiting on a cycle need not be in the cycle."""
    reverse: dict[Key, list[Key]] = defaultdict(list)
    order: list[Key] = []
    seen: set[Key] = set()
    for root in graph:
        stack = [(root, False)]
        while stack:
            key, leaving = stack.pop()
            if leaving:
                order.append(key)
            elif key not in seen:
                seen.add(key)
                stack.append((key, True))
                for dep in graph[key]:
                    if dep in graph:
                        reverse[dep].append(key)
                        stack.append((dep, False))

    cycles = set()
    for root in reversed(order):
        if root not in seen:
            continue
        component = set()
        todo = [root]
        while todo:
            key = todo.pop()
            if key in seen:
                seen.remove(key)
                component.add(key)
                todo.extend(reverse[key])
        if len(component) > 1 or root in graph[root]:
            cycles.update(component)
    return cycles


async def dependency_facts(
    db: AsyncSession, cards: dict[Key, RoomTaskRow], roots: Iterable[Key]
) -> tuple[dict[Key, str], set[Key]]:
    statuses: dict[Key, str] = {}
    graph: dict[Key, set[Key]] = {}
    outside = set()
    todo = list(roots)
    while todo:
        key = todo.pop()
        if key in statuses:
            continue
        row = cards.get(key)
        if row is None:
            outside.add(key)
            continue
        if not may_name(row):
            continue
        statuses[key] = row.status
        if row.status not in _TERMINAL:
            graph[key] = {(row.room, dep) for dep in row.depends_on or []}
            todo.extend(graph[key])

    def take(item: Any) -> set[Key]:
        key = (item.room, item.task_id)
        if key in statuses or not may_name(item):
            return set()
        statuses[key] = item.status
        if not item.edges:
            return set()
        graph[key] = {(item.room, dep) for dep in item.edges}
        return graph[key]

    requested = set(outside)
    deeper: set[Key] = set()
    for part in key_parts(outside):
        named = set(part)  # of_keys may also return the room of one key with the number of another
        for item in await db.execute(_named(part)):
            if (item.room, item.task_id) in named:
                deeper.update(take(item))
    outside = deeper.difference(statuses, requested)
    while outside:
        requested.update(outside)
        resume: set[Key] = set()
        for part in key_parts(outside):
            query = _reachable(part, sqlite=db.get_bind().dialect.name == "sqlite")
            for item in await db.execute(query):
                edges = take(item)
                if item.personal is not False:
                    resume.update(edges)
        outside = resume.difference(statuses, requested)
    return statuses, _cycles(graph)
