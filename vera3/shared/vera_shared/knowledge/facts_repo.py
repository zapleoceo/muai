"""Версии фактов в `knowledge_facts`: новая ревизия события и его отзыв. Транзакцию ведёт `processing`."""
from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.knowledge.events_view import event_key
from vera_shared.knowledge.facts import (
    LIVE,
    Evidence,
    Fact,
    FactStatus,
    WrongEvent,
    move,
    retract_source,
    revise,
)
from vera_shared.knowledge.queue import Change, Mutation, SourceRef

_COLUMNS = (
    "SELECT f.entity_id, f.attribute, f.value, f.author, e.source, e.account, e.event_id, f.revision, f.unit,"
    " f.valid_from, f.valid_to, f.status, f.version, CAST(f.derived_from AS text), f.seq FROM ")
_SELECT = _COLUMNS + "knowledge_facts f JOIN knowledge_events e ON e.event_key = f.event_key WHERE "
_DERIVED = _COLUMNS + (
    "unnest(CAST(:ids AS varchar[])) AS basis(id) JOIN knowledge_facts f ON f.current"
    " AND f.derived_from @> jsonb_build_array(jsonb_build_object('fact_id', basis.id))"
    " JOIN knowledge_events e ON e.event_key = f.event_key WHERE f.status = ANY(CAST(:live AS varchar[]))")
_LIVE = sorted(str(status) for status in LIVE)


def _fact(row: Any) -> Fact:
    basis = tuple(Evidence(e["fact_id"], SourceRef(*e["source"])) for e in json.loads(row[13]))
    return Fact(row[0], row[1], row[2], row[3], SourceRef(row[4], row[5], row[6], row[7]), row[8], row[9],
                row[10], FactStatus(row[11]), row[12], basis, row[14])


def _params(fact: Fact) -> dict[str, Any]:
    basis = [{"fact_id": e.fact_id, "source": [e.source.source, e.source.account, e.source.event_id,
                                               e.source.revision]} for e in fact.derived_from]
    return {"id": fact.fact_id, "version": fact.version, "event": event_key(*fact.source.event),
            "revision": fact.source.revision, "seq": fact.seq, "entity": fact.entity_id,
            "attribute": fact.attribute, "value": fact.value, "unit": fact.unit, "author": fact.author,
            "valid_from": fact.valid_from, "valid_to": fact.valid_to, "status": fact.status,
            "basis": json.dumps(basis, ensure_ascii=False)}


async def load_history(s: AsyncSession, fact_id: str) -> list[Fact]:
    rows = await s.execute(text(_SELECT + "f.fact_id = :id ORDER BY f.version"), {"id": fact_id})
    return [_fact(row) for row in rows]


async def _event_facts(s: AsyncSession, key: str) -> dict[str, Fact]:
    rows = await s.execute(text(
        _SELECT + "f.current AND f.event_key = :key AND f.status = ANY(CAST(:live AS varchar[]))"),
        {"key": key, "live": _LIVE})
    return {fact.fact_id: fact for fact in map(_fact, rows)}


async def _with_derived(s: AsyncSession, facts: dict[str, Fact]) -> dict[str, Fact]:
    """Факты и всё, что из них выведено, по цепочке."""
    found, edge = dict(facts), list(facts)
    while edge:
        rows = await s.execute(text(_DERIVED), {"live": _LIVE, "ids": edge})
        fresh = {f.fact_id: f for f in map(_fact, rows) if f.fact_id not in found}
        found, edge = {**found, **fresh}, list(fresh)
    return found


async def _save(s: AsyncSession, versions: list[Fact]) -> None:
    """Последняя в списке версия факта становится действующей."""
    if not versions:
        return
    last = {fact.fact_id: fact.version for fact in versions}
    await s.execute(text("UPDATE knowledge_facts SET current = false"
                         " WHERE current AND fact_id = ANY(CAST(:ids AS varchar[]))"), {"ids": list(last)})
    await s.execute(text(
        "INSERT INTO knowledge_facts (fact_id, version, current, event_key, revision, seq, entity_id, attribute,"
        " value, unit, author, valid_from, valid_to, status, derived_from) VALUES (:id, :version, :current,"
        " :event, :revision, :seq, :entity, :attribute, :value, :unit, :author, :valid_from, :valid_to, :status,"
        " CAST(:basis AS jsonb)) ON CONFLICT (fact_id, version) DO UPDATE SET"
        " status = EXCLUDED.status, current = EXCLUDED.current"),
        [{**_params(fact), "current": fact.version == last[fact.fact_id]} for fact in versions])


def next_versions(history: list[Fact], fact: Fact, mutation: Mutation) -> list[Fact]:
    """Версии, которые надо записать: прежняя с новым статусом и новая. Поля новой берутся из разбора целиком."""
    fresh = replace(fact, source=mutation.ref, seq=mutation.seq, status=FactStatus.PROPOSED, version=1)
    if not history:
        return [fresh]
    last = history[-1]
    fresh = replace(fresh, version=last.version + 1)
    if last.status not in LIVE:
        return [fresh]
    *_, old, _ = revise(history, fact.value, mutation)
    return [old, fresh]


async def store_facts(s: AsyncSession, mutation: Mutation, facts: Iterable[Fact]) -> None:
    """Полный набор фактов этой ревизии: чего в нём больше нет, становится superseded."""
    found = {fact.fact_id: fact for fact in facts}
    if any(fact.source.event != mutation.ref.event for fact in found.values()):
        raise WrongEvent("a fact of another event")
    versions = [move(old, FactStatus.SUPERSEDED)
                for fact_id, old in (await _event_facts(s, event_key(*mutation.ref.event))).items()
                if fact_id not in found]
    for fact_id, fact in found.items():
        versions += next_versions(await load_history(s, fact_id), fact, mutation)
    await _save(s, versions)


async def supersede_before(s: AsyncSession, key: str, seq: int) -> int:
    """Факты события из ревизий старше `seq` больше не действуют. → сколько снято. Строку события держит вызывающий."""
    old = [fact for fact in (await _event_facts(s, key)).values() if fact.seq < seq]
    await _save(s, [move(fact, FactStatus.SUPERSEDED) for fact in old])
    return len(old)


async def retract_facts(s: AsyncSession, mutation: Mutation) -> set[str]:
    """Снимает факты события и всё выведенное из них. → id снятых."""
    if mutation.change is not Change.RETRACTED:
        raise ValueError("retract_facts needs a retraction")
    facts = await _with_derived(s, await _event_facts(s, event_key(*mutation.ref.event)))
    after, hit = retract_source(facts, mutation)
    await _save(s, [after[fact_id] for fact_id in sorted(hit)])
    return hit
