"""Слияние и ссылки на карточку вне графа: факты, входящие, контрагенты Финансов.

Внешнего ключа у них нет, поэтому без переноса они остались бы на удалённом номере. У входящих,
контрагентов и автора факта меняется только номер карточки. От темы факта зависит и `fact_id`, поэтому он
пересчитывается вместе с ней, иначе новая ревизия события не нашла бы прежнюю версию. В отчёт
идут только номера и хэши, без содержимого.
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.graph.merge_errors import MergeError
from vera_shared.graph.merge_report import MergeReport, Recorder
from vera_shared.graph.outside_refs import existing_tables
from vera_shared.knowledge.entity_keys import entity_key
from vera_shared.knowledge.facts_lock import lock_fact_moves
from vera_shared.knowledge.queue import digest

_LINKS = {"inbox_items": "counterparty_entity_id", "fin_parties": "entity_id"}
CHUNK = 1000


async def move_outside_refs(s: AsyncSession, rec: Recorder, keep_id: int,
                            drop_ids: list[int]) -> None:
    tables = await existing_tables(s)
    if "knowledge_facts" in tables:
        await lock_fact_moves(s)
    for drop_id in drop_ids:
        for table, column in _LINKS.items():
            if table in tables and (ids := list((await s.execute(text(
                    f"UPDATE {table} SET {column} = :keep WHERE {column} = :drop RETURNING id"),
                    {"keep": keep_id, "drop": drop_id})).scalars())):
                rec.report.outside.append({"table": table, "entity_id": drop_id, "ids": ids})
        if "knowledge_facts" in tables:
            await _move_facts(s, rec.report, keep_id, drop_id)
            await _move_authors(s, rec.report, keep_id, drop_id)


async def _move_facts(s: AsyncSession, report: MergeReport, keep_id: int, drop_id: int) -> None:
    rows = (await s.execute(text(
        "SELECT DISTINCT f.fact_id, f.attribute, e.source, e.account, e.event_id FROM knowledge_facts f"
        " JOIN knowledge_events e ON e.event_key = f.event_key WHERE f.entity_id = :drop"),
        {"drop": entity_key(drop_id)})).all()
    if not rows:
        return
    renamed = {old: digest(entity_key(keep_id), *claim)[:20] for old, *claim in rows}
    if await _taken(s, renamed.values()):
        raise MergeError(f"у карточек {keep_id} и {drop_id} есть один и тот же факт из одного события: "
                         "слияние смешало бы его версии")
    await _rename_facts(s, renamed, keep_id)
    report.outside.append({"table": "knowledge_facts", "entity_id": drop_id, "renamed": renamed})


async def _taken(s: AsyncSession, fact_ids: Iterable[str]) -> bool:
    query = text("SELECT 1 FROM knowledge_facts WHERE fact_id = :id LIMIT 1")
    for fact_id in fact_ids:
        if (await s.execute(query, {"id": fact_id})).first():
            return True
    return False


async def _move_authors(s: AsyncSession, report: MergeReport, keep_id: int, drop_id: int) -> None:
    """Номера фактов здесь уже новые: `_move_facts` прошёл раньше."""
    rows = (await s.execute(text(
        "UPDATE knowledge_facts SET author = :keep WHERE author = :drop RETURNING fact_id, version, current"),
        {"keep": entity_key(keep_id), "drop": entity_key(drop_id)})).all()
    if not rows:
        return
    authors: dict[str, list[int]] = {}
    for fact_id, version, _ in rows:
        authors.setdefault(fact_id, []).append(version)
    report.outside.append({"table": "knowledge_facts", "entity_id": drop_id, "authors": authors,
                           "current": [fact_id for fact_id, _, current in rows if current]})


async def _return_authors(s: AsyncSession, keep_id: int, entry: dict[str, Any]) -> None:
    """Перенесённые версии и более поздние версии тех же фактов: их событие тоже вернулось прежнему автору."""
    for fact_id, versions in entry["authors"].items():
        later = max(versions) if fact_id in entry["current"] else None
        await s.execute(text(
            "UPDATE knowledge_facts SET author = :drop WHERE author = :keep AND fact_id = :id AND (version IN :versions"
            f"{'' if later is None else ' OR version > :later'})").bindparams(bindparam("versions", expanding=True)),
            {"drop": entity_key(entry["entity_id"]), "keep": entity_key(keep_id), "id": fact_id, "versions": versions,
             **({} if later is None else {"later": later})})


async def _rename_facts(s: AsyncSession, renamed: dict[str, str], entity_id: int) -> None:
    await s.execute(text("UPDATE knowledge_facts SET fact_id = :new, entity_id = :entity WHERE fact_id = :old"),
                    [{"old": old, "new": new, "entity": entity_key(entity_id)} for old, new in renamed.items()])
    # Выведенные факты ссылаются на основание по его id.
    derived = (await s.execute(text(
        "SELECT fact_id, version, CAST(derived_from AS text) FROM knowledge_facts"
        " WHERE CAST(derived_from AS text) <> '[]'"))).all()
    for fact_id, version, raw in derived:
        basis = json.loads(raw)
        if not any(e["fact_id"] in renamed for e in basis):
            continue
        for e in basis:
            e["fact_id"] = renamed.get(e["fact_id"], e["fact_id"])
        json_type = "jsonb" if s.get_bind().dialect.name == "postgresql" else "text"
        await s.execute(text(f"UPDATE knowledge_facts SET derived_from = CAST(:basis AS {json_type})"
                             " WHERE fact_id = :id AND version = :version"),
                        {"basis": json.dumps(basis, ensure_ascii=False), "id": fact_id, "version": version})


async def return_outside_refs(s: AsyncSession, report: MergeReport) -> None:
    """Обратно к прежней карточке; строка, которую с тех пор отдали другой, остаётся у неё."""
    if any(entry["table"] == "knowledge_facts" for entry in report.outside):
        await lock_fact_moves(s)
    # С конца: номера фактов в записи верны на её момент.
    for entry in reversed(report.outside):
        if "authors" in entry:
            await _return_authors(s, report.keep_id, entry)
            continue
        if entry["table"] == "knowledge_facts":
            if await _taken(s, entry["renamed"]):
                raise MergeError(f"факт карточки {entry['entity_id']} после слияния записан заново: "
                                 "отмена смешала бы его версии")
            await _rename_facts(s, {new: old for old, new in entry["renamed"].items()}, entry["entity_id"])
            continue
        column = _LINKS[entry["table"]]
        query = text(f"UPDATE {entry['table']} SET {column} = :drop WHERE {column} = :keep AND id IN :ids"
                     ).bindparams(bindparam("ids", expanding=True))
        params: dict[str, Any] = {"drop": entry["entity_id"], "keep": report.keep_id}
        for start in range(0, len(entry["ids"]), CHUNK):
            await s.execute(query, {**params, "ids": entry["ids"][start:start + CHUNK]})
