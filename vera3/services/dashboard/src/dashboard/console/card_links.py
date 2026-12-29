"""С какими карточками связана эта: зависимости в обе стороны и общая пачка (docs/console-board-cards.md). Только чтение.

Общий PR отдельно не читается: он уже есть в `revisions` каждой карточки доски."""
from __future__ import annotations

from sqlalchemy import cast, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.redact_view import redact_view

from dashboard.console.areas import AreaRules
from dashboard.console.contracts import LinkedCard
from dashboard.console.waits import may_show

LIMIT = 20


def _names(s: AsyncSession, task_id: str):
    """Карточки, которые сами ждут эту."""
    t = RoomTaskRow
    if s.get_bind().dialect.name == "sqlite":
        deps = func.json_each(t.depends_on).table_valued("value")
        return select(1).select_from(deps).where(deps.c.value == task_id).correlate(t).exists()
    return cast(t.depends_on, JSONB).contains(func.jsonb_build_array(task_id))


async def linked_cards(s: AsyncSession, row: RoomTaskRow, rules: AreaRules) -> list[LinkedCard]:
    """Зависимости открытой карточки, законченные тоже: первые `LIMIT` в каждую сторону."""
    t, e = RoomTaskRow, RoomTaskEventRow
    number = select(func.min(e.id)).where(e.room == t.room, e.task_id == t.task_id).correlate(t).scalar_subquery()
    wanted = [str(d) for d in row.depends_on or [] if str(d) != row.task_id]
    sides = [("needs", t.task_id.in_(wanted))] if wanted else []
    sides.append(("blocks", _names(s, row.task_id)))
    found: list[LinkedCard] = []
    for relation, condition in sides:
        rows = await s.execute(select(t, number).where(t.room == row.room, t.task_id != row.task_id, condition)
                               .order_by(t.created_at.desc()).limit(LIMIT))
        found.extend(LinkedCard(room=card.room, task_id=card.task_id, number=ident, relation=relation, status=card.status,
                                title=redact_view(card.title or "") or card.task_id)
                     for card, ident in rows if may_show(row, card, rules))
    return found
