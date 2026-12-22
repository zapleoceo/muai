"""The Dot receiver uses the same Room entry point as the installed connector."""
from types import SimpleNamespace

import pytest
from vera_mcp.room_task_tools import room_task_open


@pytest.mark.asyncio
async def test_normalized_direct_task_replay_preserves_identity_and_one_card(sqlite_db, monkeypatch):
    monkeypatch.setenv("ROOM_NAMES", "main")
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": "dot"})))
    source = "Sentinel_synthetic_test_message"
    request = {"task_id": f"dm-{source}", "ctx": ctx, "project": "Office", "title": "Synthetic check",
               "next_action": "Check the normalized task", "responsible": "dot", "auto_pickup": True,
               "refs": [{"kind": "source", "ref": source}]}
    first = await room_task_open(**request)
    second = await room_task_open(**request)
    assert first["created"] and not second["created"]
    card = second["task"]
    assert card["created_by"] == card["responsible"] == "dot"
    assert card["project"] == "Office"
    assert any(ref["ref"] == source for ref in card["refs"])
    assert second["task"]["task_id"] == first["task"]["task_id"]
