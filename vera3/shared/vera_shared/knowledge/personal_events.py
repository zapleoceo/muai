"""События, названные личными не отметкой на самой записи, а рядом с ней: карточкой Офиса, диспетчером или ответом.

Нужно разбору фактов: пустую отметку он читает как рабочую (решение владельца 27.12.2026), поэтому явное «личное»
ищется во всех местах, куда его пишут.
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.inbox.clarification import KIND as CLARIFICATION
from vera_shared.inbox.policy import EVENT_KIND
from vera_shared.room.personal import private_project
from vera_shared.room.privacy import personal_card_events

#: Документы с проектом, у которых ключ — номер события.
_EVENT_DOCS = (EVENT_KIND, CLARIFICATION, "finance_event_result")


async def explicitly_personal(s: AsyncSession, event_ids: Iterable[int]) -> set[int]:
    ids = set(event_ids)
    if not ids:
        return set()
    refs = [str(ident) for ident in ids]
    verdicts = await s.execute(select(Item.source_ref, Item.kv_receipt["project"].as_string()).where(
        Item.source_kind == "event", Item.source_ref.in_(refs)))
    answers = await s.execute(select(Doc.id, Doc.body["project"].as_string()).where(
        Doc.kind.in_(_EVENT_DOCS), Doc.id.in_(refs)))
    named = {int(ref) for ref, project in [*verdicts.all(), *answers.all()] if private_project(project)}
    return named | await personal_card_events(s, ids)
