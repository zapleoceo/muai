"""Алиасы человека → id отправителя, по которым считаются его сообщения."""
from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from vera_shared.graph.dedup_store import telegram_sender_ids
from vera_shared.timeutil import utc_naive_now


def _alias(source: str, identifier: str) -> dict[str, str]:
    return {"source": source, "identifier": identifier, "display_name": None}


def test_user_prefixed_telegram_alias_gives_the_bare_sender_id():
    assert telegram_sender_ids([_alias("telegram", "user:325037876")]) == ["325037876"]


def test_bare_and_negative_ids_are_kept():
    aliases = [_alias("telegram", "42"), _alias("telegram", "user:-7")]
    assert telegram_sender_ids(aliases) == ["42", "-7"]


def test_other_sources_usernames_and_chats_are_ignored():
    aliases = [
        _alias("gmail", "a@itstep.org"),
        _alias("slack", "user:U09FA7CDSPJ"),
        _alias("telegram", "chat:-100123"),
        _alias("telegram", "user:olga"),
    ]
    assert telegram_sender_ids(aliases) == []


@pytest_asyncio.fixture
async def db(tmp_path):
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models, models_graph  # noqa: F401
    from vera_shared.db.engine import Base, init_engine

    engine_mod._engine = None
    engine_mod.AsyncSessionLocal = None
    engine = await init_engine(f"sqlite+aiosqlite:///{tmp_path / 'ctx.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await engine.dispose()
    engine_mod._engine = None
    engine_mod.AsyncSessionLocal = None


async def _message(n: int, sender: int, days_ago: int, status: str = "done") -> None:
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    at = utc_naive_now() - timedelta(days=days_ago)
    async with get_session() as s:
        s.add(EventRow(source="telegram", source_event_id=f"synthetic:{n}",
                       content_text="x", occurred_at=at, received_at=at,
                       triage_status=status, metadata_={"sender_id": str(sender)}))


@pytest.mark.asyncio
async def test_merged_card_counts_the_account_messages_of_the_last_30_days(db):
    from vera_shared.graph import repo
    from vera_shared.graph.dedup import get_entity_context, merge_entities

    card = await repo.upsert_entity(type="person", name="Synthetic Card",
                                    source="gmail", identifier="card@example.test")
    account = await repo.upsert_entity(type="person", name="Synthetic Account",
                                       source="telegram", identifier="user:900000001")
    await _message(1, 900000001, days_ago=1)
    await _message(2, 900000001, days_ago=29)
    await _message(3, 900000001, days_ago=31)
    await _message(4, 900000001, days_ago=2, status="hidden")
    await _message(5, 900000002, days_ago=1)

    assert (await get_entity_context(card))["recent_30d_messages"] == 0
    assert (await get_entity_context(account))["recent_30d_messages"] == 2

    await merge_entities(card, account)

    assert (await get_entity_context(card))["recent_30d_messages"] == 2
