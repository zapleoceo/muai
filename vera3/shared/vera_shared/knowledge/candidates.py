"""Непроверенные факты: отдельный список и решение человека о каждом. На страницы Wiki они не попадают."""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.answers import load_questions
from vera_shared.knowledge.event_context import load_contexts
from vera_shared.knowledge.events_view import EventView, event_key
from vera_shared.knowledge.extraction import EventContext, kept_out, topic_of
from vera_shared.knowledge.facts import Fact, FactStatus, move
from vera_shared.knowledge.facts_lock import lock_fact_writes
from vera_shared.knowledge.facts_repo import load_history, save_verdict
from vera_shared.knowledge.intake_repo import load_views
from vera_shared.knowledge.scope import Reader
from vera_shared.knowledge.wiki import Statement, open_facts, topic_names

#: Ждут решения. Отклонённые можно перечитать отдельно: ошибочный отказ исправляется.
WAITING = (FactStatus.PROPOSED, FactStatus.DISPUTED)


class NoSuchFact(ValueError):
    """Кандидата с таким номером нет."""


class FactMoved(ValueError):
    """Решать уже не о том: версия сменилась, решено раньше или источник изменился."""


@dataclass(frozen=True)
class Candidates:
    """`closed` — кандидаты без доступного источника: они не показываются и не подтверждаются."""
    items: tuple[Statement, ...]
    titles: dict[str, str]
    closed: int = 0


async def load_candidates(rejected: bool = False, reader: Reader = Reader.OWNER) -> Candidates:
    """Свежие первыми."""
    async with get_session() as s:
        found, total = await open_facts(s, reader, *((FactStatus.REJECTED,) if rejected else WAITING))
        names = await topic_names(s, (st.topic for st in found))
    items = sorted((st for st in found if st.topic in names), key=lambda st: (st.occurred_at, st.key), reverse=True)
    return Candidates(tuple(items), {key: name for key, (name, _) in names.items()}, total - len(items))


async def decide(fact_id: str, version: int, confirm: bool, reviewer: str) -> FactStatus:
    """Подтвердить или отклонить ту версию, которую человек видел. Подтверждение заново сверяет источник.

    Отклонить можно и подтверждённое: так отзывают ошибку."""
    wanted = FactStatus.CONFIRMED if confirm else FactStatus.REJECTED
    async with get_session() as s:
        await lock_fact_writes(s)
        # Строка события — общий замок с проходом и вторым таким же решением.
        row_id = (await s.execute(text(
            "SELECT e.event_row_id FROM knowledge_events e JOIN knowledge_facts f ON f.event_key = e.event_key"
            " WHERE f.current AND f.fact_id = :id FOR UPDATE OF e"), {"id": fact_id})).first()
        if row_id is None:
            raise NoSuchFact(fact_id)
        fact = (await load_history(s, fact_id))[-1]
        if fact.version != version or fact.status not in (*WAITING, FactStatus.CONFIRMED, FactStatus.REJECTED):
            raise FactMoved(fact_id)
        if fact.status is wanted or (confirm and not await _still_said(s, fact, row_id[0])):
            raise FactMoved(fact_id)
        await save_verdict(s, move(fact, wanted), reviewer)
    return wanted


async def _still_said(s: AsyncSession, fact: Fact, row_id: int | None) -> bool:
    """Событие открыто в той же ревизии, вопрос тот же, тема прежняя: её могли сменить проект и отметка «личное»."""
    is_open = (await load_accounts(s)).is_open
    heads = await load_views(s, [row_id] if row_id else [], is_open)
    view = next((v for v in heads if isinstance(v, EventView) and v.ref == fact.source), None)
    if view is None:
        return False
    state = (await s.execute(text("SELECT seq, retracted FROM knowledge_events WHERE event_key = :key"),
                             {"key": event_key(*fact.source.event)})).one()
    question = (await load_questions(s, [view], is_open)).get(view.row_id)
    # Кандидата цикла правил сверяют по тому же правилу, по которому он записан.
    contexts = await load_contexts(s, [view.row_id], unmarked_is_work=fact.rule is not None and fact.run_id is None)
    context = contexts.get(view.row_id, EventContext())
    return (tuple(state) == (fact.seq, False) and fact.question == (question.ref if question else None)
            and not kept_out(view, context, question) and fact.entity_id == topic_of(context, question))
