"""Пульт, этап 3: агент за хабом — тот же агент для Офиса (сообщения, карточки, аренды)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from vera_mcp.hub_delegate import HUB_AGENT_HEADER, delegated_client
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomCursorRow, RoomTaskRow
from vera_shared.room import messages, task_queue, tasks
from vera_shared.room.personal import (
    agent_aliases,
    plain_agent,
    private_recipient,
    same_agent,
)
from vera_shared.timeutil import utc_naive_now

HEADER = [(HUB_AGENT_HEADER, b"claude")]


def test_name_comes_only_from_the_hub_service_client():
    assert delegated_client("hub", HEADER) == "claude"
    for name in ("owner", "vera", "office-qa", "office_dashboard", "office-dashboard", "sim", "watchdog", "hub"):
        assert delegated_client("hub", [(HUB_AGENT_HEADER, name.encode())]) == "hub", name


def test_foreign_client_with_the_same_header_stays_itself():
    assert delegated_client("codex", HEADER) == "codex"
    assert delegated_client("hub/claude", HEADER) == "hub/claude"


def test_older_hub_names_read_as_the_agent():
    assert plain_agent("hub/dot") == "dot" and plain_agent("dot") == "dot" and plain_agent(None) == ""
    assert agent_aliases("dot") == ("dot", "hub/dot") == agent_aliases("hub/dot")
    assert same_agent("hub/dot", "dot") and same_agent("dot", "dot")
    assert not same_agent("hub/dot", "codex") and not same_agent(None, "") and not same_agent("", "")
    assert private_recipient("hub/claude-duet", None) and private_recipient("claude-duet", None)
    assert not private_recipient("hub/codex", None)


async def _post(mid: str, sender: str, to: str | None) -> None:
    await messages.post_message(room="main", message_id=mid, from_agent=sender, body=mid, to_agent=to)


@pytest.mark.asyncio
async def test_agent_through_the_hub_reads_its_own_and_takes_a_card(sqlite_db):
    me = delegated_client("hub", HEADER)
    await _post("direct", "codex", "claude")
    await _post("legacy", "codex", "hub/claude")
    await _post("mine-old", "hub/claude", "codex")
    await _post("mine-new", "claude", "codex")
    await _post("other", "claude", "gemini")
    items, _ = await messages.inbox(agent=me, room="main", consumer="default", limit=10)
    assert [m["message_id"] for m in items] == ["direct", "legacy"]
    t = await tasks.claim(room="main", task_id="HUB1", agent=me, lease_seconds=600)
    assert t["lease_holder"] == "claude"
    again = await tasks.claim(room="main", task_id="HUB1", agent="claude", lease_seconds=600)
    assert again["fencing_token"] == t["fencing_token"], "X напрямую продлевает аренду X через хаб"
    codex, _ = await messages.inbox(agent="codex", room="main", consumer="default", limit=10)
    assert {m["message_id"] for m in codex} == {"mine-old", "mine-new"}


@pytest.mark.asyncio
async def test_older_hub_records_stay_visible(sqlite_db):
    now = utc_naive_now()
    async with get_session() as s:
        s.add(RoomTaskRow(room="main", task_id="OLD1", title="old", created_by="hub/claude",
                          status="in_progress", fencing_token=3, paths=[], lease_holder="hub/claude",
                          lease_until=now + timedelta(minutes=10), personal=False))
        s.add(RoomCursorRow(agent="hub/claude", room="main", consumer="default", last_message_id=1))
    await _post("seen", "codex", "hub/claude")
    await _post("fresh", "codex", "claude")
    items, cursor = await messages.inbox(agent="claude", room="main", consumer="default", limit=10)
    assert cursor == 1 and [m["message_id"] for m in items] == ["fresh"]
    assert [t["task_id"] for t in await task_queue.held_by(room="main", agent="claude")] == ["OLD1"]
    t = await tasks.update(room="main", task_id="OLD1", agent="claude", fencing_token=3, note="тот же агент")
    assert t["fencing_token"] == 3
    renewed = await tasks.claim(room="main", task_id="OLD1", agent="claude", lease_seconds=600)
    assert (renewed["lease_holder"], renewed["fencing_token"]) == ("claude", 3)
    with pytest.raises(tasks.TaskBusy):
        await tasks.claim(room="main", task_id="OLD1", agent="codex", lease_seconds=600)
