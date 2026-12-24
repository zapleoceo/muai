from datetime import datetime, timedelta
from unittest.mock import ANY

import pytest
from dashboard.console.task_effort import task_effort
from vera_shared.db.models import UsageLogRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 21, 12)
NOTHING = {"performers": [], "performed": [], "work_seconds": None, "work_partial": False, "work_paused": 0, "holding": None,
           "tokens": None, "tokens_uncertain": False, "tokens_partial": False}


def ago(seconds):
    return NOW - timedelta(seconds=seconds)


def card(room="main", **fields):
    return RoomTaskRow(room=room, task_id="T", created_by="creator", responsible="assigned", created_at=ago(100), **fields)


def event(seconds, kind, session="runner", agent="dot", room="main", **data):
    return RoomTaskEventRow(room=room, task_id="T", kind=kind, session=session,
                            agent=agent, data=data, at=ago(seconds))


def usage(tokens, workflow="office-run", event_id=None, **meta):
    return UsageLogRow(provider="broker", model="test", capability="run", workflow=workflow,
                       tokens_in=tokens, tokens_out=0, meter=meta, event_id=event_id, created_at=ago(5))


async def test_work_intervals_without_pauses_or_waits(sqlite_db):
    async with sqlite_db() as db:
        db.add_all([
            card(status="done"), card("other"),
            event(100, "claimed"), event(95, "paused"), event(90, "resumed"),
            event(85, "waiting", until_seconds=5), event(70, "progress"),
            event(60, "handoff_accept", session=None, agent="helper"),
            event(50, "review", session=None, agent="helper"),
            event(20, "done", session=None, agent="helper"),
            event(5, "claimed", room="other", session="private"),
            event(2, "done", room="other", session="private"),
            event(-1, "claimed", session="future"),
        ])
        await db.flush()
        assert await task_effort(db, "main", "T", NOW) == {
            "performers": ["runner", "helper"], "performed": [
                {"name": "runner", "agent": "dot", "since": ago(100), "until": ago(60)},
                {"name": "helper", "agent": "helper", "since": ago(60), "until": ago(50)}], "work_seconds": None, "work_partial": True, "work_paused": 0,
            "holding": {"seconds": 80, "marked": None, "waited": 10, "unmarked": 70, "at_least": False},
            "tokens": None, "tokens_uncertain": False, "tokens_partial": False,
        }
        assert (await task_effort(db, "other", "T", NOW))["holding"]["seconds"] == 3


async def test_owner_controls_are_global_and_lease_caps_work(sqlite_db):
    async with sqlite_db() as db:
        db.add_all([
            card(lease_until=ago(5)), event(100, "claimed"),
            event(80, "paused", agent="owner", session=None, by="owner"),
            event(70, "watchdog_action", agent="owner", action="owner_snooze", until=ago(30).isoformat()),
            event(50, "resumed", agent="owner", session=None, by="owner"),
            event(40, "heartbeat"), event(20, "progress"),
        ])
        await db.flush()
        result = await task_effort(db, "main", "T", NOW)
        assert result["performers"] == ["runner"]
        assert result["work_seconds"] is None and result["holding"]["seconds"] == 95


async def test_tokens_match_exact_task_and_proven_single_event_workflows(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", "main")
    async with sqlite_db() as db:
        receipt = usage(11, task="T", counted=True, cache=200)
        receipt.tokens_out = 4
        db.add_all([
            card(), card("other"), receipt,
            InboxItemRow(source_kind="event", source_ref="22", task_id="T"),
            usage(2, "server-dispatcher", task="T", counted=True),
            usage(3, "media_vision", event_id=22),
            usage(4, "rel_verify", event_id=22, task="T", counted=True),
            usage(100, "triage", event_id=22), usage(200, "media_vision", event_id=22, task="T2"),
            usage(300, task="T", room="other", counted=True), usage(400, task="T2", counted=True),
        ])
        await db.flush()
        assert await task_effort(db, "main", "T", NOW) == {
            # The cache of the first receipt was counted apart from its input, and its writes are not known.
            **NOTHING, "tokens": 224, "tokens_partial": True,
        }
        assert (await task_effort(db, "other", "T", NOW))["tokens"] == 300
        db.add(usage(2, task="T", counted=False))
        await db.flush()
        assert (await task_effort(db, "main", "T", NOW))["tokens"] is None


async def test_known_zero_and_active_lease(sqlite_db):
    async with sqlite_db() as db:
        db.add_all([card(lease_until=ago(-10)), event(10, "claimed"), usage(0, task="T", counted=True)])
        await db.flush()
        assert await task_effort(db, "main", "T", NOW) == {
            **NOTHING, "performers": ["runner"], "performed": ANY, "work_partial": True, "work_paused": 0, "tokens": 0,
            "holding": {"seconds": 10, "marked": None, "waited": 0, "unmarked": 10, "at_least": False},
        }
        assert await task_effort(db, "other", "T", NOW) == NOTHING
