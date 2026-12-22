"""Read-only feed tests through the Room MCP tool and actual task transitions."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from vera_mcp import room_tools as r
from vera_shared.db.engine import get_session
from vera_shared.room import handoff, task_changes, task_progress, tasks
from vera_shared.room.task_events import record_event

pytestmark = pytest.mark.asyncio


async def _claim(name: str, room: str = "main") -> None:
    await tasks.claim(room=room, task_id=name, agent="claude", lease_seconds=600,
                      session="other", title="Private task title")


async def test_tail_heartbeat_and_blocker(sqlite_db, monkeypatch) -> None:
    monkeypatch.setenv("ROOM_NAMES", "main,other")
    assert (await r.room_task_changes())["next_after_id"] == 0
    await _claim("one")
    start = await r.room_task_changes()
    assert start["changes"] == []
    await _claim("foreign", "other")
    await tasks.update(room="main", task_id="one", agent="claude", fencing_token=1,
                       extend_seconds=300)
    empty = await r.room_task_changes(after_id=start["next_after_id"])
    assert not empty["changes"] and empty["next_after_id"] == start["next_after_id"]
    await task_progress.set_state(room="main", task_id="one", agent="claude",
                                  fencing_token=1, state="blocked", reason="Sensitive content")
    page = await r.room_task_changes(after_id=empty["next_after_id"])
    assert page["changes"] == [{"revision": page["next_after_id"],
                                "task_id": "one", "kind": "blocked"}]
    assert not page["has_more"] and not page["retry"]
    assert (await r.room_task_changes(room="other", after_id=0))["changes"][0]["task_id"] == "foreign"
    with pytest.raises(ValueError, match="not open"):
        await r.room_task_changes(room="private", after_id=0)


async def test_replay_resume_and_handoff(sqlite_db) -> None:
    await _claim("A")
    await handoff.offer(room="main", task_id="A", agent="claude", fencing_token=1,
                        to_agent="codex")
    await handoff.accept(room="main", task_id="A", agent="codex", session="acer")
    await tasks.release(room="main", task_id="A", agent="codex", fencing_token=2, status="done")
    first = await r.room_task_changes(after_id=0, limit=2)
    assert first["has_more"]
    assert first == await r.room_task_changes(after_id=0, limit=2)
    await _claim("B")
    events = first["changes"]
    page = first
    while page["has_more"]:
        page = await r.room_task_changes(after_id=page["next_after_id"], limit=2)
        events.extend(page["changes"])
    history = [e for k in ("A", "B") for e in (await r.room_task_history(k))["events"]]
    assert events == [{"task_id": e["task_id"], "revision": e["id"], "kind": e["kind"]}
                      for e in history]
    assert {"handoff_offer", "handoff_accept", "done"} <= {e["kind"] for e in events}


async def test_metadata_without_progress_and_blocked_release(sqlite_db) -> None:
    await _claim("A")
    cursor = (await r.room_task_changes())["next_after_id"]
    for _ in range(2):
        row = await tasks.update(room="main", task_id="A", agent="claude", fencing_token=1,
                                 next_action="check", responsible="peer", extend_seconds=600)
        assert row["last_progress_at"] is None
    await tasks.release(room="main", task_id="A", agent="claude", fencing_token=1, status="blocked")
    out = await r.room_task_changes(after_id=cursor)
    assert [e["kind"] for e in out["changes"]] == ["metadata_updated", "released"]
    history = (await r.room_task_history("A", since_id=cursor))["events"]
    assert [e["kind"] for e in history] == ["metadata_updated", "released"]
    assert history[-1]["data"]["status"] == "blocked"


async def test_old_heartbeat_rows_are_still_read(sqlite_db) -> None:
    await _claim("A")
    cursor = (await r.room_task_changes())["next_after_id"]
    async with get_session() as s:
        for data in (None, {"metadata_changed": True}):
            await record_event(s, room="main", task_id="A", kind="heartbeat",
                               agent="claude", data=data)
    out = await r.room_task_changes(after_id=cursor)
    assert [e["kind"] for e in out["changes"]] == ["metadata_updated"]
    assert out["next_after_id"] == cursor + 2


async def test_defer_until_concurrent_writer_finishes(sqlite_db, monkeypatch) -> None:
    await _claim("A")
    with monkeypatch.context() as m:
        m.setattr(task_changes, "_writer_pending", AsyncMock(return_value=True))
        for cursor in (0, None):
            page = await r.room_task_changes(after_id=cursor)
            assert page["retry"] and not page["changes"] and page["next_after_id"] == cursor
    assert len((await r.room_task_changes(after_id=0))["changes"]) == 2


@pytest.mark.parametrize(("cursor", "limit"), [(-1, 1), (0, 201), (2**63, 2), (None, 0)])
async def test_invalid_input(cursor: int | None, limit: int) -> None:
    with pytest.raises(ValueError):
        await r.room_task_changes(after_id=cursor, limit=limit)


async def test_compare_sizes(sqlite_db) -> None:
    for n in range(15):
        await _claim(f"sample-{n}")
    cursor = (await r.room_task_changes())["next_after_id"]
    empty = await r.room_task_changes(after_id=cursor)
    await task_progress.set_state(room="main", task_id="sample-1", agent="claude",
                                  fencing_token=1, state="blocked", reason="Waiting for input")
    changes = await r.room_task_changes(after_id=cursor)
    board = await r.room_tasks(queue="open")
    sizes = [len(json.dumps(item, separators=(",", ":"), ensure_ascii=False).encode())
             for item in (empty, changes, board)]
    print("JSON bytes (empty, blocked, board):", sizes)
    assert sizes[0] < sizes[1] < sizes[2] // 10
