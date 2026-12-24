"""Questions of executors in tests. Without a mark a question waits for PM, Duet and DOT, not for the owner."""
from __future__ import annotations

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomTaskQuestionRow
from vera_shared.office import pm_engine


async def for_the_owner() -> None:
    """Every open question is now the owner's, as after a request for his approval."""
    async with get_session() as db:
        for qid in list(await db.scalars(select(RoomTaskQuestionRow.qid).where(RoomTaskQuestionRow.status == "open"))):
            await db.merge(ConsoleStudioItemRow(kind=pm_engine.MARK, id=str(qid), body={"state": pm_engine.WITH_OWNER}))
