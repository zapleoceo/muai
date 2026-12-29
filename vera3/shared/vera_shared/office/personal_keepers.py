"""Кто ведёт личный контур: Claude Duet и DOT всегда, другие сессии DOT добавляет владелец в Пульте.

Правило читает `personal.private_recipient` без базы, поэтому список копируется в память процесса. Процесс, который
его ещё не прочёл, знает только Duet и DOT."""
from __future__ import annotations

import time
from collections.abc import Iterable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.room import personal

KIND, IDENT = "office_personal_contour", "main"
WAIT_MINUTES = 15
MAX_WAIT_MINUTES = 24 * 60
MAX_SESSIONS = 20
MAX_SESSION = 128
FRESH_S = 5.0
_read_at = float("-inf")


async def _body(s: AsyncSession) -> dict[str, Any]:
    row = await s.get(Item, (KIND, IDENT), populate_existing=True)
    return row.body if row else {}


async def sessions(s: AsyncSession) -> list[str]:
    """Добавленные владельцем метки, без DOT и Duet."""
    return list((await _body(s)).get("sessions") or ())


async def wait_minutes(s: AsyncSession) -> int:
    return (await _body(s)).get("minutes") or WAIT_MINUTES


async def refresh(s: AsyncSession | None = None) -> None:
    """Перечитать список, если копия старше FRESH_S."""
    global _read_at
    if time.monotonic() - _read_at < FRESH_S:
        return
    if s is None:
        async with get_session() as own:
            names = await sessions(own)
    else:
        names = await sessions(s)
    personal.add_sessions(names)
    _read_at = time.monotonic()


async def _save(**changes: Any) -> None:
    async with get_session() as s:
        row = await s.get(Item, (KIND, IDENT), with_for_update=True)
        if row is None:
            s.add(Item(kind=KIND, id=IDENT, body=changes))
        else:
            row.body = {**row.body, **changes}
        await s.commit()


async def save_sessions(names: Iterable[str]) -> None:
    """Выбор владельца. DOT в списке лишний: он ведёт личное всегда."""
    clean = dict.fromkeys(name.strip() for name in names)
    chosen = [name for name in clean if name and name != personal.DOT]
    if len(chosen) > MAX_SESSIONS or any(len(name) > MAX_SESSION for name in chosen):
        raise ValueError(f"at most {MAX_SESSIONS} sessions of {MAX_SESSION} characters")
    await _save(sessions=chosen)
    personal.add_sessions(chosen)


async def set_wait_minutes(minutes: int) -> None:
    if not 1 <= minutes <= MAX_WAIT_MINUTES:
        raise ValueError(f"minutes must be 1..{MAX_WAIT_MINUTES}")
    await _save(minutes=minutes)
