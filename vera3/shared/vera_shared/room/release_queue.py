"""Очередь выпуска: готовый PR серверного разработчика ждёт серверного выпуска.

Карточка остаётся `blocked` и свободной, а её срок и причина ожидания называют серверный выпуск и PR. Метка
`QUEUE_MARK` отличает эту очередь от прочих ожиданий: пока срок не вышел, карточка ждёт, после срока она
в группе «застряли» (`/console/api/stuck`). Берёт карточку серверный выпуск (auto_release/hand_in.py): аренда снимает
ожидание сама, отдельного шага нет. Права эта метка не даёт и не меняет."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

#: сколько серверный выпуск может не брать карточку, прежде чем она попадёт в «застряли»
RELEASE_DUE = timedelta(hours=2)
QUEUE_MARK = "Очередь выпуска: "


def reason(owner: str, pr_url: str) -> str:
    """Причина ожидания: кто ведёт выпуск и какой PR выпускать."""
    return f"{QUEUE_MARK}{owner}. {pr_url}"


def queued(row: Any) -> bool:
    """Свободная карточка в очереди выпуска."""
    return bool(row.status == "blocked" and not row.lease_holder and row.waiting_until
                and (row.waiting_reason or "").startswith(QUEUE_MARK))


def overdue(row: Any, now: datetime) -> bool:
    return queued(row) and row.waiting_until <= now


def who(row: Any) -> str:
    """Кто ведёт выпуск, из причины ожидания."""
    return (row.waiting_reason or "").removeprefix(QUEUE_MARK).split(". ", 1)[0]
