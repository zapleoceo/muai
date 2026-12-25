"""Снятие фактов, под которыми больше нет источника: событие отозвано или изменилось, вопрос пропал."""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.knowledge.events_view import event_key
from vera_shared.knowledge.facts import FactStatus, move
from vera_shared.knowledge.facts_lock import lock_fact_writes
from vera_shared.knowledge.facts_pass_repo import forget_events
from vera_shared.knowledge.facts_repo import (
    current_facts,
    retract_facts,
    save_versions,
    supersede_before,
)
from vera_shared.knowledge.queue import Change, Mutation, SourceRef

_MOVED_ON = "(e.retracted OR f.seq < e.seq)"
_NO_QUESTION = ("f.question_key IS NOT NULL AND (qe.event_key IS NULL OR qe.retracted"
                " OR qe.revision <> f.question_revision)")


async def drop_moved_on() -> int:
    """Снимает факты, чьё событие отозвано или изменилось либо чей вопрос пропал. → сколько снято."""
    async with get_session() as s:
        await lock_fact_writes(s)
        moved = await current_facts(s, _MOVED_ON, {})
        dropped = 0
        for source in {fact.source.event: fact.source for fact in moved}.values():
            dropped += await _drop_event(s, source)
        orphans = await current_facts(s, _NO_QUESTION, {})
        # Строка события раньше строк фактов, как везде: иначе взаимная блокировка с решением человека.
        await forget_events(s, [event_key(*fact.source.event) for fact in orphans])
        await save_versions(s, [move(fact, FactStatus.SUPERSEDED) for fact in orphans])
    return dropped + len(orphans)


async def _drop_event(s: AsyncSession, source: SourceRef) -> int:
    key = event_key(*source.event)
    row = (await s.execute(text("SELECT seq, retracted FROM knowledge_events WHERE event_key = :key FOR UPDATE"),
                           {"key": key})).one()
    if row[1]:
        return len(await retract_facts(s, Mutation(source, Change.RETRACTED, row[0])))
    return await supersede_before(s, key, row[0])
