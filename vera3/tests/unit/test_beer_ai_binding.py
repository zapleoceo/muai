"""A Telegram account and its owner-bound group determine the project, never the text."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from brain_triage.postprocess import postprocess_triage
from brain_triage.result_write import write_results
from sqlalchemy import delete, select
from test_knowledge_extraction import _mutation, _view
from test_tg_ingest_dedup import User, _msg
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.inbox.display_scope import DisplayScope
from vera_shared.inbox.policy import resolve_project
from vera_shared.knowledge.event_context import load_contexts
from vera_shared.knowledge.extraction import EventContext, rule_facts
from vera_shared.projects.telegram_binding import bound_groups, verified_events

KEY = "4212345678"
CHAT = -1004212345678
GROUP = {"chat_id": CHAT, "chat_kind": "group", "is_group": False, "is_supergroup": True}


class Channel(SimpleNamespace):
    """Telethon reports a supergroup as a channel."""


def member(source: str = "owner:beer-ai", project: str = "beer-ai") -> ProjectMembershipRow:
    return ProjectMembershipRow(kind="chat", key=KEY, project=project, source=source)


@pytest.mark.asyncio
async def test_live_group_lands_in_the_inbox_filter_and_memory(sqlite_db, monkeypatch) -> None:
    from ingestor_telegram import message_save

    async with sqlite_db() as db:
        db.add(member())
    monkeypatch.setattr(message_save, "sync_message_entities", AsyncMock())
    monkeypatch.setattr(message_save, "own_message_count", AsyncMock(return_value=2))
    monkeypatch.setattr(message_save, "min_own_messages", AsyncMock(return_value=1))
    sender = User(id=7, first_name="Test", username=None)
    for ident in (int(KEY), int(KEY) + 1):
        group = Channel(id=ident, title="BEER AI", megagroup=True)
        msg = _msg(11, group, sender, "BEER AI")
        assert await message_save.save_message(SimpleNamespace(), msg, me_id=1)
        assert not await message_save.save_message(SimpleNamespace(), msg, me_id=1)
    scope = DisplayScope("", "beer-ai", {}, {})
    async with sqlite_db() as db:
        rows = list(await db.scalars(select(EventRow).where(scope.predicate(EventRow.project))))
        [event] = rows
        assert event.metadata_["chat_id"] == CHAT and event.metadata_["chat_kind"] == "group"
        assert await verified_events(db, [event.id]) == {event.id}
        choice = await resolve_project({"id": event.id, "source": event.source, "account": event.account,
                                        "meta": event.metadata_}, db)
        assert (choice.reason, choice.project) == ("verified", "beer-ai")
        written = await write_results([event], [(event.id, "done", {"project": "other"}, None)], {})
        assert written.accepted_ids == [event.id]
        await db.refresh(event)
        assert event.project == event.triage_metadata["project"] == "beer-ai"
        view = _view("Решили перенести встречу", ("decision", "Решили перенести встречу"))
        [fact] = rule_facts(view, EventContext(event.project, 7), _mutation(view))
        assert fact.entity_id == "project:beer-ai"
        assert not rule_facts(view, EventContext(event.project, 7, personal=True), _mutation(view))
        assert (await load_contexts(db, [event.id]))[event.id].topic == "project:beer-ai"
        await db.execute(delete(ProjectMembershipRow).where(ProjectMembershipRow.key == KEY))
        assert (await load_contexts(db, [event.id]))[event.id].topic is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("account", "change", "source"), [
    ("userbot", {"chat_kind": "private"}, "owner:beer-ai"),
    ("userbot", {"chat_kind": "channel"}, "owner:beer-ai"),
    ("tg:second", {}, "owner:beer-ai"),
    ("userbot", {"chat_id": CHAT - 1}, "owner:beer-ai"),
    ("userbot", {}, "name"),
])
async def test_lookalikes_are_not_bound(sqlite_db, account: str, change: dict, source: str) -> None:
    async with sqlite_db() as db:
        db.add(member(source))
    row = {"source": "telegram", "account": account, "meta": {**GROUP, **change}, "content": "BEER AI",
           "project": "beer-ai"}
    assert (await resolve_project(row)).project is None
    assert postprocess_triage({"project": "beer-ai"}, "telegram")["project"] == "other"


@pytest.mark.asyncio
async def test_conflicting_chat_membership_stops_assignment(sqlite_db) -> None:
    async with sqlite_db() as db:
        db.add_all([member(), member("folder", "itstep")])
    async with sqlite_db() as db:
        assert not await bound_groups(db, [KEY])
        choice = await resolve_project({"source": "telegram", "account": "userbot", "meta": GROUP}, db)
        assert choice.reason == "project_conflict" and choice.project is None
