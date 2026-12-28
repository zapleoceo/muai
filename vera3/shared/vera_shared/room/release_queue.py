"""Очередь выпуска: готовый PR серверного разработчика ждёт живого исполнителя с правом выпуска.

Карточка остаётся `blocked` и свободной, а её срок и причина ожидания называют получателя и PR. Метка
`QUEUE_MARK` отличает эту очередь от прочих ожиданий: пока срок не вышел, карточка ждёт, после срока она
в группе «застряли» (`/console/api/stuck`). Берёт карточку получатель через room_task_claim: аренда снимает
ожидание сама, отдельного шага нет. Права эта метка не даёт и не меняет."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

#: сколько получатель выпуска может не брать карточку, прежде чем она попадёт в «застряли»
RELEASE_DUE = timedelta(hours=2)
QUEUE_MARK = "Очередь выпуска: "
NOBODY = "никто не назначен"
_MAX_WHY = 160


def reason(owner: str | None, pr_url: str, why: str | None = None) -> str:
    """Причина ожидания: кто получил запрос (или почему никто) и какой PR выпускать."""
    named = owner or (f"{NOBODY} ({why[:_MAX_WHY].replace('. ', '; ')})" if why else NOBODY)
    return f"{QUEUE_MARK}{named}. {pr_url}"


def due_at(owner: str | None, now: datetime) -> datetime:
    """Срок получателя; без получателя карточка просрочена сразу, ждать некого."""
    return now + RELEASE_DUE if owner else now


def queued(row: Any) -> bool:
    """Свободная карточка в очереди выпуска."""
    return bool(row.status == "blocked" and not row.lease_holder and row.waiting_until
                and (row.waiting_reason or "").startswith(QUEUE_MARK))


def overdue(row: Any, now: datetime) -> bool:
    return queued(row) and row.waiting_until <= now


def who(row: Any) -> str:
    """Получатель или «никто не назначен» из причины ожидания."""
    return (row.waiting_reason or "").removeprefix(QUEUE_MARK).split(". ", 1)[0]
