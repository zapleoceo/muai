"""Пульт, этап 3: агент за хабом — тот же агент для Офиса (сообщения, карточки, аренды)."""
from __future__ import annotations

import pytest
from vera_mcp.hub_delegate import HUB_AGENT_HEADER, delegated_client
from vera_shared.room import messages, tasks
from vera_shared.room.personal import addressee, plain_agent

HEADER = [(HUB_AGENT_HEADER, b"claude")]


def test_name_comes_only_from_the_hub_service_client():
    assert delegated_client("hub", HEADER) == "claude"
    for name in ("owner", "vera", "office-qa", "office_dashboard", "office-dashboard", "sim", "watchdog", "hub"):
        assert delegated_client("hub", [(HUB_AGENT_HEADER, name.encode())]) == "hub", name


def test_foreign_client_with_the_same_header_stays_itself():
    assert delegated_client("codex", HEADER) == "codex"
    assert delegated_client("hub/claude", HEADER) == "hub/claude"


def test_an_older_setting_reads_as_the_agent():
    assert plain_agent("hub/dot") == "dot" and plain_agent("dot") == "dot" and plain_agent(None) == ""


def test_an_old_address_becomes_the_agent():
    assert addressee("hub/dot") == "dot" and addressee("dot") == "dot"
    assert addressee(None) is None and addressee("hub/") == "hub/", "письмо одному не становится письмом всем"


async def _post(mid: str, sender: str, to: str | None) -> None:
    await messages.post_message(room="main", message_id=mid, from_agent=sender, body=mid, to_agent=to)


@pytest.mark.asyncio
async def test_agent_through_the_hub_reads_its_own_and_takes_a_card(sqlite_db):
    me = delegated_client("hub", HEADER)
    await _post("direct", "codex", "claude")
    await _post("mine", "claude", "codex")
    await _post("other", "codex", "gemini")
    items, _ = await messages.inbox(agent=me, room="main", consumer="default", limit=10)
    assert [m["message_id"] for m in items] == ["direct"]
    t = await tasks.claim(room="main", task_id="HUB1", agent=me, lease_seconds=600)
    assert t["lease_holder"] == "claude"
    again = await tasks.claim(room="main", task_id="HUB1", agent="claude", lease_seconds=600)
    assert again["fencing_token"] == t["fencing_token"], "X напрямую продлевает аренду X через хаб"
