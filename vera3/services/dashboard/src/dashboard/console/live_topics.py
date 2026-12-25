"""Курсоры тем живых обновлений, кроме `tasks` (у неё своё окно в `live.py`).

Новая тема = проба здесь + `pg_notify('console_live', '<тема>')` из триггера или кода.
Курсор — непрозрачная строка: клиент только сравнивает её и передаёт в `?since=`.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session

from dashboard.console import live_repo
from dashboard.console.presence import presence_version


async def _inbox(s: AsyncSession) -> str:
    return str(await live_repo.last_inbox_event_id(s))


async def _inbox_feed(s: AsyncSession) -> str:
    return await live_repo.inbox_items_version(s)


PROBES: dict[str, Callable[[AsyncSession], Awaitable[str]]] = {
    "inbox": _inbox,
    "inbox_feed": _inbox_feed,
    "prefs": live_repo.prefs_version,
    "hub": live_repo.hub_version,
    "presence": presence_version,
}

# Сигнал темы будит и пробы, у которых своего NOTIFY нет: лента входящих живёт на `inbox_items`,
# а их правки шлют `inbox` (миграция 100). Тема без записи здесь будит только свою пробу.
WAKES: dict[str, tuple[str, ...]] = {"inbox": ("inbox", "inbox_feed")}


def woken(notified: Iterable[str]) -> set[str]:
    """Пробы, которые надо перечитать по сигналам этих тем; `*` (обрыв LISTEN) — все."""
    out: set[str] = set()
    for topic in notified:
        if topic == "*":
            return set(PROBES)
        out.update(name for name in WAKES.get(topic, (topic,)) if name in PROBES)
    return out


async def probe(topics: Iterable[str]) -> dict[str, str]:
    """Курсоры только названных тем одной сессией; пустой список — ни одного запроса."""
    wanted = set(topics)
    names = [topic for topic in PROBES if topic in wanted]
    if not names:
        return {}
    async with get_session() as s:
        return {topic: await PROBES[topic](s) for topic in names}


async def probe_all() -> dict[str, str]:
    return await probe(PROBES)
