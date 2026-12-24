"""Обход журнала частями, поиск пар переводов и платежей, названных банком: проход
читает ограниченное число строк, за круг просматривается всё.

Место хранится в состоянии очереди (`finance_backlog`), поэтому перезапуск продолжает круг. Сбой прохода места не
меняет: та же часть читается снова.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from dashboard.console.financier import deps_ledger, own_transfer
from dashboard.console.financier.deps import Unavailable

Find = Callable[[list[dict[str, Any]], set[str]], Awaitable[list[int] | Unavailable]]
PAGE = 200  # операций сверяется за проход вместе с теми, что ждут разбора


@dataclass(frozen=True)
class Scan:
    cursor: int  # последняя просмотренная операция, 0 — новый круг
    waiting: list[int]  # повод найден, но до разбора очередь ещё не дошла

    def without(self, reviewed: set[int]) -> Scan:
        """Операция, чью пару проверить не удалось, тоже уходит: её снова найдёт следующий круг, остальные она не держит."""
        return replace(self, waiting=[ident for ident in self.waiting if ident not in reviewed])


async def advance(refs: set[str], saved: dict[str, Any], find: Find | None = None) -> Scan:
    """`find` отбирает операции для разбора, по умолчанию половины переводов.

    Проверяются те, кто уже ждёт, и следующая часть журнала. Источник недоступен: место прежнее.
    """
    before = Scan(int(saved.get("cursor") or 0), list(saved.get("waiting") or [])[:PAGE])
    room = PAGE - len(before.waiting)
    kept = await deps_ledger.transactions(refs, ids=before.waiting, limit=PAGE) if before.waiting else []
    page = await deps_ledger.transactions(refs, after_id=before.cursor, limit=room) if room else []
    if isinstance(kept, Unavailable) or isinstance(page, Unavailable):
        return before
    found = await (find or own_transfer.waiting)(list({tx["id"]: tx for tx in (*kept, *page)}.values()), refs)
    if isinstance(found, Unavailable):
        return before
    cursor = before.cursor if not room else page[-1]["id"] if len(page) == room else 0
    return Scan(cursor, sorted(found))
