"""Actual normalized fixtures, never raw production messages."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from console_kit import client, console_app, seed_tasks
from dashboard.console import office_telemetry
from dashboard.console.office_telemetry_samples import (
    _period_metrics,
    record_queue_sample,
)
from dashboard.console.office_telemetry_timing import at_iso
from sqlalchemy import select, update
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task

PATH = "/console/api/office/telemetry"
NOW = datetime(2026, 12, 23, 12, 0)


@pytest.fixture(autouse=True)
def _no_snapshot():
    office_telemetry.snapshots.clear()


async def seed_telemetry(monkeypatch) -> None:
    monkeypatch.setattr(office_telemetry, "utc_naive_now", lambda: NOW)
    td = Task(
        room="main",
        task_id="done-id",
        title="raw-private-title",
        created_by="vera",
        status="done",
        created_at=NOW - timedelta(hours=8),
        updated_at=NOW - timedelta(hours=3),
        fencing_token=1,
    )
    ta = Task(
        room="main",
        task_id="active-id",
        title="raw-private-title",
        created_by="vera",
        status="in_progress",
        priority=1,
        created_at=NOW - timedelta(hours=5),
        updated_at=NOW,
        fencing_token=1,
        lease_holder="dot",
        lease_until=NOW + timedelta(hours=4),
    )
    tx = Task(
        room="main",
        task_id="unknown-end",
        created_by="vera",
        status="open",
        created_at=NOW - timedelta(hours=7),
        updated_at=NOW - timedelta(hours=2),
        fencing_token=2,
    )
    te = Task(
        room="main",
        task_id="expired",
        created_by="vera",
        status="open",
        created_at=NOW - timedelta(hours=8),
        updated_at=NOW - timedelta(hours=1),
        fencing_token=1,
        refs=[{"kind": "event", "ref": "event-5"}],
        lease_holder="codex",
        lease_until=NOW - timedelta(hours=2),
    )
    cancelled = Task(
        room="main", task_id="cancelled-id", created_by="vera", status="cancelled",
        created_at=NOW - timedelta(hours=8), updated_at=NOW - timedelta(hours=3), fencing_token=2,
    )
    regular_priority_three = Task(
        room="main", task_id="priority-three", created_by="vera", status="open", priority=3,
        created_at=NOW - timedelta(hours=3), updated_at=NOW,
    )
    deferred = Task(
        room="main", task_id="deferred", created_by="vera", status="open", priority=2,
        created_at=NOW - timedelta(hours=3), updated_at=NOW,
        waiting_until=NOW + timedelta(hours=3),
    )
    foreign = Task(
        room="main",
        task_id="STP-1234",
        created_by="vera",
        status="open",
        priority=0,
        created_at=NOW - timedelta(hours=3),
        updated_at=NOW,
    )
    async with get_session() as db:
        db.add_all([td, ta, tx, te, cancelled, regular_priority_three, deferred, foreign])
        await db.flush()
        db.add_all(
            [
                Inbox(
                    source_kind="event",
                    source_ref="event-1",
                    source="telegram",
                    status="new",
                    received_at=NOW - timedelta(hours=3),
                    task_id="done-id",
                ),
                Inbox(
                    source_kind="event",
                    source_ref="event-2",
                    source="gmail",
                    status="deciding",
                    received_at=NOW - timedelta(hours=2),
                    task_id="done-id",
                ),
                Inbox(
                    source_kind="event",
                    source_ref="event-3",
                    source="gmail",
                    status="decided",
                    received_at=NOW - timedelta(hours=1),
                ),
                Inbox(
                    source_kind="event", source_ref="event-5", source="telegram", status="new",
                    received_at=NOW - timedelta(hours=1), decision="pending",
                ),
                Inbox(
                    source_kind="event", source_ref="event-6", source="telegram", status="new",
                    received_at=NOW - timedelta(hours=1),
                ),
                Question(
                    room="main",
                    task_id="active-id",
                    asked_by="claude",
                    question="raw-question",
                    status="answered",
                ),
                Question(
                    room="main",
                    task_id="unknown-end",
                    asked_by="dot",
                    question="raw-question",
                    status="open",
                ),
                Item(
                    kind="inbox_clarification",
                    id="event-4",
                    body={"room": "main", "status": "open", "question": "raw-inbox"},
                ),
            ]
        )
        for task_id, kind, hours, actor, fence in [
            ("done-id", "claimed", -6, "claude", 1),
            ("done-id", "offer_accepted", -6, "claude", 1),
            ("done-id", "heartbeat", -4, "claude", 1),
            ("done-id", "done", -3, "claude", 1),
            ("cancelled-id", "claimed", -7, "vera", 2),
            ("cancelled-id", "cancelled", -3, "vera", 2),
            ("active-id", "claimed", -2, "dot", 1),
            ("active-id", "heartbeat", -1, "dot", 1),
            ("unknown-end", "claimed", -4, "codex", 1),
            ("unknown-end", "lease_expired", -2, None, 1),
            ("expired", "claimed", -5, "codex", 1),
            ("expired", "lease_expired", -1, None, 1),
            ("expired", "paused", -1, "owner", 1),
        ]:
            db.add(
                Event(
                    room="main",
                    task_id=task_id,
                    at=NOW + timedelta(hours=hours),
                    kind=kind,
                    agent=actor,
                    fencing_token=fence,
                    text="raw-private-log",
                )
            )
        await db.flush()
        await record_queue_sample(db, "main", NOW - timedelta(minutes=21))
        await record_queue_sample(db, "main", NOW - timedelta(minutes=20, seconds=10))
        await record_queue_sample(db, "main", NOW - timedelta(minutes=6))


@pytest.mark.asyncio
async def test_office_telemetry_only_observed_values(sqlite_db, monkeypatch):
    await seed_telemetry(monkeypatch)
    app = console_app()
    async with client(app, signed_in=False) as anon, client(app) as owner:
        assert (await anon.get(PATH)).status_code == 401
        reply = await owner.get(PATH)
        assert reply.status_code == 200
        assert reply.headers["cache-control"] == "no-store"
        data = reply.json()
        assert data["current"]["tasks"]["total"] == 5
        assert data["current"]["inbox"] == {
            "total": 1,
            "states": {"waiting": 1},
        }
        assert data["current"]["tasks"]["states"] == {
            "owner": 1,
            "answered": 1,
            "paused": 1,
            "deferred": 1,
            "waiting": 1,
        }
        assert data["current"]["tasks"]["priorities"] == {"1": 1, "2": 3, "3": 1}
        assert sorted(data["current"]["questions"], key=lambda x: x["agent"]) == [
            {"agent": "Claude", "open": 0, "answered": 1},
            {"agent": "Автор не зафиксирован", "open": 1, "answered": 0},
            {"agent": "Дот", "open": 1, "answered": 0},
        ]
        assert [row["at"][11:16] for row in data["observations"]] == ["11:39", "11:54"]
        assert {(row["inbox"], row["tasks"]) for row in data["observations"]} == {(1, 5)}
        metrics = data["period_metrics"]
        assert metrics["coverage"] == "partial"
        assert metrics["gaps"] == 1
        assert metrics["first"] == data["observations"][0]["at"]
        assert metrics["last"] == data["observations"][-1]["at"]
        assert metrics["inbox"] == {"delta": 0, "arrived": 5}
        assert metrics["tasks"] == {"delta": 0, "created": 7, "done": 1, "cancelled": 1}
        assert (
            "raw-" not in reply.text
            and "STP-1234" not in reply.text
            and "active-id" not in reply.text
        )
        spans = data["leases"]["spans"]
        assert [
            (s["agent"], s["start"][11:16], s["end"][11:16], s["end_kind"])
            for s in spans
        ] == [
            ("Claude", "06:00", "09:00", "done"),
            ("Codex", "07:00", "10:00", "lease_expired"),
            ("Вера", "05:00", "09:00", "cancelled"),
            ("Дот", "10:00", "12:00", "observed"),
        ]
        assert data["leases"]["gaps"] == 1
        assert sum(row["counts"].get("created", 0) for row in data["task_flow"]) == 7
        assert sum(row["counts"].get("done", 0) for row in data["task_flow"]) == 1
        assert sum(row["counts"].get("email", 0) for row in data["inbox_flow"]) == 2
        assert sum(row["counts"].get("telegram", 0) for row in data["inbox_flow"]) == 3
        assert sum(row["counts"].get("cancelled", 0) for row in data["task_flow"]) == 1
        assert (await owner.get(PATH, params={"period": "7d"})).status_code == 200
        assert (await owner.get(PATH, params={"period": "30d"})).status_code == 200
        assert (await owner.get(PATH, params={"period": "invalid"})).status_code == 422
    async with get_session() as db:
        ids = list(
            await db.scalars(
                select(Item.id).where(Item.kind == "office_telemetry_snapshot")
            )
        )
        assert len(ids) == 2


@pytest.mark.asyncio
async def test_every_agent_holding_a_card_now_has_a_bar_up_to_now(sqlite_db, monkeypatch):
    """`seed_tasks` runs on the real clock: at 11:45-12:00 on the day of NOW it adds a second bar."""
    await seed_tasks()
    claimed = NOW - timedelta(minutes=10)
    async with get_session() as db:
        await db.execute(update(Event).values(at=claimed))
        await db.execute(update(Task).values(created_at=claimed, updated_at=claimed))
        await db.execute(update(Task).where(Task.task_id == "T-held").values(
            lease_until=claimed + timedelta(seconds=900)))
    await seed_telemetry(monkeypatch)
    async with client(console_app()) as owner:
        spans = (await owner.get(PATH)).json()["leases"]["spans"]
    assert [(s["agent"], s["start"][11:16], s["end_kind"])
            for s in spans if s["end"] == at_iso(NOW)] == [
        ("Claude", "11:50", "observed"), ("Дот", "10:00", "observed")]


def test_delta_requires_two_actual_samples_and_preserves_sign():
    start = NOW - timedelta(hours=1)
    rows = [
        {"at": at_iso(start + timedelta(minutes=20)), "inbox": 2, "tasks": 9},
        {"at": at_iso(NOW - timedelta(minutes=15)), "inbox": 7, "tasks": 5},
    ]
    for count, coverage in [(0, "none"), (1, "single"), (2, "partial")]:
        metrics = _period_metrics(rows[:count], [], [], start, NOW, False)
        assert metrics["coverage"] == coverage
        assert metrics["inbox"]["delta"] == (5 if count == 2 else None)
        assert metrics["tasks"]["delta"] == (-4 if count == 2 else None)
    assert _period_metrics(rows, [], [], start, NOW, True)["flow_limited"] is True
