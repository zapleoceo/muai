"""Какие операции без контрагента смотреть в этом проходе. Чтение ограничено, за круг просматривается весь журнал.

Проход берёт следующую часть журнала от сохранённого места, операции, разобранные только что, и несколько открытых
вопросов по кругу. К ним дочитываются операции тех же вопросов. Что не поместилось, остаётся следующему проходу.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select

from dashboard.console.financier import backlog_queue, backlog_reads, bank_rule
from dashboard.console.financier.journal import columns, named_in, naming
from dashboard.console.financier.tables import suggestions_table
from dashboard.console.financier.text_groups import GROUP, PREFIX, candidates, mark
from dashboard.console.studio_team import state as st

PAGE = 200  # операций из журнала за проход и столько же из только что разобранных
MEMBERS = 2000  # операций, дочитанных по уже открытым вопросам
RECHECK = 5  # открытых вопросов сверяется по кругу
Row = dict[str, Any]


@dataclass(frozen=True)
class View:
    operations: dict[int, Row]
    free: set[int]  # о них можно спрашивать
    opened: list[Row]  # открытые вопросы и предложения о них
    page: set[int]
    cursor: int  # 0 — новый круг
    recheck: int


def mine(row: Row) -> bool:
    return row["key"].startswith(PREFIX)


async def _open_rows(*where: Any, limit: int | None = None) -> list[Row]:
    t = suggestions_table.c
    async with st._use() as s:
        found = await s.execute(columns().where(t.status == "open", *where).order_by(t.id).limit(limit))
        return [dict(row) for row in found.mappings()]


async def _of_groups(keys: Iterable[str]) -> list[Row]:
    return await _open_rows(func.substr(suggestions_table.c.key, 1, GROUP).in_(sorted(keys)))


async def known_groups(keys: Iterable[str]) -> frozenset[str]:
    """О каких из групп уже спрашивали: ключ первой ревизии равен ключу группы."""
    t = suggestions_table.c
    async with st._use() as s:
        return frozenset(await s.scalars(select(t.key).where(t.kind == "question", t.key.in_(sorted(keys)))))


def _closed(operations: list[Row], rows: list[Row]) -> set[int]:
    """Операции из чужих предложений, из принятых и из вопросов, на которые владелец отвечать отказался.

    Решение по вопросу касается только названных в нём операций и только пока операция не изменилась.
    """
    marks = {tx["id"]: mark(tx) for tx in operations if candidates(tx)}
    found = set()
    for row in rows:
        if mine(row) and row["status"] == "open" or row["status"] == "rejected" and row["kind"] != "question":
            continue
        said = row["payload"].get("marks") if mine(row) else None
        found |= {ident for ident in named_in(row) if said is None or said.get(str(ident)) == marks.get(ident)}
    return found


async def _askable(refs: set[str], version: str, now: datetime, operations: list[Row], paired: Iterable[int]) -> set[int]:
    if not operations:
        return set()
    ids = [tx["id"] for tx in operations]
    rows, refused = await naming(ids), await bank_rule.refused_keys()
    asked = {ident for row in rows if mine(row) and row["status"] == "open" for ident in named_in(row)}
    closed = _closed(operations, rows) | await bank_rule.planned(ids)
    due = set(await backlog_queue.due(refs, version, now, fresh=now.replace(tzinfo=UTC), limit=len(ids),
                                      paired=paired, only=ids))
    # Операция уже заданного вопроса остаётся в нём и на время повторного разбора.
    return {tx["id"] for tx in operations if candidates(tx) and not tx["known"] and tx["id"] not in closed
            and ((key := bank_rule.key_of(tx)) is None or key in refused)
            and (tx["id"] in asked or tx["outcome"] == "done" and tx["id"] not in due)}


async def read(refs: set[str], version: str, now: datetime, saved: Row, touched: Iterable[int],
               paired: Iterable[int]) -> View:
    page = await backlog_reads.unnamed(refs, after=int(saved.get("cursor") or 0), limit=PAGE)
    ids = [*page, *sorted(set(touched).difference(page))[:PAGE]]
    seen = {tx["id"]: tx for tx in await backlog_reads.operations(refs, named=False, only=ids)}
    batch = await _open_rows(suggestions_table.c.key.startswith(PREFIX),
                             suggestions_table.c.id > int(saved.get("recheck") or 0), limit=RECHECK)
    near = [*(row for row in await naming(ids) if mine(row) and row["status"] == "open"),
            *await _of_groups({key for tx in seen.values() for key in candidates(tx)})]
    homes: dict[Any, dict[int, Row]] = {}
    for row in near:
        for place in (row["key"][:GROUP], *named_in(row)):
            homes.setdefault(place, {})[row["id"]] = row
    opened = {row["id"]: row for row in batch}
    members = {ident for row in batch for ident in named_in(row)}
    taken: list[int] = []
    left = None
    for ident in ids:
        rows = {k: row for place in (ident, *(candidates(seen[ident]) if ident in seen else ()))
                for k, row in homes.get(place, {}).items()}
        more = members.union(*(named_in(row) for row in rows.values()))
        if taken and len(more) > MEMBERS:
            left = ident if ident in page else None
            break
        members, opened = more, opened | rows
        taken.append(ident)
    operations = {ident: seen[ident] for ident in taken if ident in seen}
    rest = await backlog_reads.operations(refs, named=False, only=members - operations.keys())
    operations |= {tx["id"]: tx for tx in rest}
    cursor = left - 1 if left is not None else page[-1] if len(page) == PAGE else 0
    return View(operations, await _askable(refs, version, now, list(operations.values()), paired), list(opened.values()),
                set(page), cursor, batch[-1]["id"] if len(batch) == RECHECK else 0)
