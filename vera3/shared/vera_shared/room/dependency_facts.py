"""Dependencies for display. Load only edges reachable from this page, within each room."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from sqlalchemy import Select, and_, case, column, func, select, true, tuple_, values
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.owner_block import Key, key_parts
from vera_shared.room.privacy import may_name, visible

_TERMINAL = ("done", "cancelled")


def _reachable(part: list[Key], *, sqlite: bool) -> Select:
    """UNION deduplicates vertices, even across cycles and converging branches."""
    t = RoomTaskRow
    edges = case((t.status.not_in(_TERMINAL), t.depends_on)).label("edges")
    fields = (t.room, t.task_id, t.status, edges)
    allowed = visible(t.room, t.task_id)
    if sqlite:
        initial = select(*fields).where(tuple_(t.room, t.task_id).in_(part), allowed)
    else:
        # Keep the privacy check local to each exact key. A batch-wide anti join
        # can read the entire archive to find private cards.
        roots = values(column("room", t.room.type), column("task_id", t.task_id.type),
                       name="roots").data(part)
        seed = (select(*fields).where(t.room == roots.c.room, t.task_id == roots.c.task_id, allowed)
                .correlate(roots).limit(1).lateral())
        initial = select(seed).select_from(roots.join(seed, true()))
    nodes = initial.cte("nodes", recursive=True)
    if sqlite:
        child = func.json_each(nodes.c.edges).table_valued("value")
    else:
        child = func.jsonb_array_elements_text(nodes.c.edges).table_valued("value").render_derived()
    source = nodes.join(child, true())
    match = and_(t.room == nodes.c.room, t.task_id == child.c.value, allowed)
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

    for part in key_parts(outside):
        query = _reachable(part, sqlite=db.get_bind().dialect.name == "sqlite")
        for room, task, status, edges in await db.execute(query):
            key = (room, task)
            if key not in statuses:
                statuses[key] = status
                if edges:
                    graph[key] = {(room, dep) for dep in edges}
    return statuses, _cycles(graph)
