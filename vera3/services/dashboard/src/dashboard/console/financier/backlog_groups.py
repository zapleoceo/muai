"""Группы похожих операций (`account_group`) и одно чтение журнала за проход (`one_reading`).

Ответы владельца по группам и остаток группы для вопроса считает `backlog_answers`.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from dashboard.console.financier import backlog_reads
from dashboard.console.financier.matching import account_group

_members: ContextVar[dict[str, list[int]] | None] = ContextVar("financier_group_members", default=None)


@contextmanager
def one_reading() -> Iterator[None]:
    """Один проход: журнал делится на группы один раз, дальше из базы читаются только операции нужной группы.

    Запоминаются лишь номера. Объяснения, правила и отметки каждый раз свежие, поэтому своё же решение, принятое
    минуту назад, проход видит и второй раз об этих операциях не решает."""
    token = _members.set({})
    try:
        yield
    finally:
        _members.reset(token)


async def group_rows(refs: set[str], tx: dict[str, Any]) -> list[dict[str, Any]]:
    """Операции группы, в которую входит `tx`, в нынешнем состоянии."""
    group, known = account_group(tx), _members.get()
    if not group:
        return []
    if known is None or tx["id"] not in known.get(group, ()):  # не проход, журнал ещё не прочитан или операция новее
        return (await groups(refs)).get(group, [])
    return [row for row in await backlog_reads.operations(refs, named=True, only=known[group])
            if account_group(row) == group]


async def groups(refs: set[str]) -> dict[str, list[dict[str, Any]]]:
    """Операции по группам. Правило группы одно, `account_group`, SQL его не повторяет."""
    found: dict[str, list[dict[str, Any]]] = {}
    for row in await backlog_reads.operations(refs, named=True):
        group = account_group(row)
        if group:
            found.setdefault(group, []).append(row)
    if (known := _members.get()) is not None:
        known.clear()
        known.update({group: [row["id"] for row in alike] for group, alike in found.items()})
    return found
